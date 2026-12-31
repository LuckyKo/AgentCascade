"""APIRouter — multi-endpoint selection with priority-based fallback.

Moved verbatim from api_router.py (Phase 3a pure-move refactor).

HTTP EXIT-POINT RULE: any code that opens an HTTP connection to a configured
endpoint MUST either go through :meth:`call_with_fallback` or explicitly consult
the per-normalized-base circuit breaker (:meth:`_breaker_should_skip`) before
firing. Bypass paths (context detection, image captioning) are gated in-place —
do not add new ungated ones.
"""

import collections
import copy
import json
import os
import re
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Deque, Dict, List, Optional, Tuple

import requests

from agent_cascade import settings
from agent_cascade.api_router_pkg.endpoints import (CANONICAL_AGENT_TYPES, MAX_CAPTION_LENGTH,
                                                    RATE_LIMIT_WINDOW_SECONDS, APIEndpoint,
                                                    api_endpoints_config_path,
                                                    is_live_api_endpoints_path, is_test_process,
                                                    migrate_legacy_api_endpoints_config)
from agent_cascade.api_router_pkg.fleet_limiter import FleetRateLimiter, FleetRateLimitWaitExceeded
from agent_cascade.api_router_pkg.helpers import (_interruptible_sleep,
                                                 _should_abort_lockfree)
from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.api_router_pkg.scheduler import EndpointScheduler
from agent_cascade.cost import is_priced
from agent_cascade.error_reporting import (TB_DEDUP, format_endpoint_error,
                                          is_model_scoped_failure, is_rate_limited)
from agent_cascade.exceptions import AgentTerminatedError, ContextWindowExceeded, ServerBusyError
from agent_cascade.retry_policy import POLICY_DEFAULT, RetryPolicy, calculate_backoff, is_deterministic_client_error
from agent_cascade.settings import (BREAKER_BASE_WINDOW_SECONDS, BREAKER_MAX_WINDOW_SECONDS, BREAKER_WINDOW_GROWTH,
                                    ENDPOINT_BLACKLIST_SECONDS, ENDPOINT_COOLDOWN_SECONDS,
                                    ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD, ENDPOINT_FAILURE_CLEANUP_HOURS,
                                    LLM_CALL_DEADLINE_SECONDS, REACQUIRE_TIMEOUT, SANITY_PROBE_ENABLED,
                                    SANITY_PROBE_TIMEOUT_SECONDS, SERVER_BUSY_RETRY_DELAY_SECONDS,
                                    SERVER_BUSY_WAIT_CAP_SECONDS)
from agent_cascade.utils.atomic_json import atomic_write_json

if TYPE_CHECKING:  # pragma: no cover - annotation only, avoids circular import
    from agent_cascade.agent_instance import AgentInstance

class _AppLoggerProxy:
    """Late-bound delegate to agent_cascade.log.logger (same pattern as slot_queue/scheduler)."""
    __slots__ = ()

    def __getattr__(self, name):
        from agent_cascade.log import logger as _live
        return getattr(_live, name)


logger = _AppLoggerProxy()

# Per-thread session for sanity probes — enables TCP keep-alive so N probes to the same
# host reuse one socket instead of opening N (WinError 10055 / WSAENOBUFS exhaustion fix).
# threading.local because requests.Session is NOT thread-safe; each thread gets its own
# session (and its own connection pool) while still reusing sockets within that thread.
_probe_session_local = threading.local()


def _get_probe_session() -> requests.Session:
    """Return the current thread's probe session, creating it on first use."""
    session = getattr(_probe_session_local, 'session', None)
    if session is None:
        session = requests.Session()
        _probe_session_local.session = session
    return session


# ── Sanity-probe error classification (transient vs hard) ───────────────────
# A connection-level probe failure means the host was unreachable RIGHT NOW, but
# that conflates two very different cases:
#   * transient — a client-side transport blip on a HEALTHY server. The classic
#     trigger is WinError 10055 (WSAENOBUFS): local send-buffer / ephemeral-port
#     exhaustion in connect(). The request never left the client socket; the host
#     is fine and penalizing it with a 60s cooldown is pure self-inflicted harm.
#   * hard — the host is genuinely down or misconfigured (connection refused,
#     WinError 10061, DNS failure, ...). A cooldown here is correct.
# We must NOT write a cooldown for the transient case: it is exactly the incident
# where a healthy endpoint got locked out and Security was silently demoted to the
# global default model.
_TRANSIENT_SOCKET_ERRNOS = frozenset({10048, 10053, 10055})  # EADDRINUSE / WSAECONNABORTED / WSAENOBUFS

# Carries the classification from _sanity_probe to its caller within ONE synchronous
# call: _sanity_probe is invoked at call_with_fallback's probe gate and its result is
# consumed in the same straight-line branch (no lock release, no thread hop), so a
# thread-local written there and read immediately is safe — consistent with the
# existing thread-local probe session above. Holds 'transient' | 'hard'.
_probe_err_class_local = threading.local()

# urllib3 2.x formats the socket errno into the message string ("[Errno 10055] ...")
# rather than exposing it as a structured attribute on the wrapped exceptions, so we
# also scan the (short) formatted messages for the transient codes.
_ERRNO_MSG_RE = re.compile(r'\[Errno (\d+)\]')

# Reserved pseudo endpoint-ID that rides agent_priorities[type] to opt an agent into the
# global last-active (Tier 1.5) fallback ("Use Last Endpoint"). It is NOT a real endpoint,
# so it never appears in self.endpoints; set_agent_priorities whitelists it explicitly so
# the live REST/WS save path does not strip it (from_dict already preserves it). The web UI
# selector emits this same literal. Single source of truth — see web_ui/app.js and
# tests/test_use_last_endpoint.py which mirror the literal.
USE_LAST_ENDPOINT = '__use_last_endpoint__'

# Endpoint-failover notice pushed onto the canonical _tool_warnings system-notification
# queue (same queue/drain as memory hints) when a successful call lands off the chain head.
ENDPOINT_FAILOVER_WARNING_PREFIX = '[ENDPOINT FALLBACK]'
ENDPOINT_FAILOVER_FAILED_LABEL = 'failed:'
ENDPOINT_FAILOVER_ACTIVE_LABEL = 'active:'
ENDPOINT_FAILOVER_HEALTH_HINT = 'check system_info for Endpoint Health.'


def _iter_probe_error_chain(exc: BaseException):
    """Yield ``exc`` and every nested exception reachable via args / .reason / __cause__ / __context__.

    urllib3 wraps the socket OSError in layers (requests.ConnectionError -> MaxRetryError
    -> NewConnectionError) where the errno may sit on an attribute, in a nested arg, or only
    in the formatted message string — this walks all of them.
    """
    seen = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        for a in getattr(e, 'args', ()):
            if isinstance(a, BaseException):
                stack.append(a)
        reason = getattr(e, 'reason', None)
        if isinstance(reason, BaseException):
            stack.append(reason)
        nxt = getattr(e, '__cause__', None) or getattr(e, '__context__', None)
        if isinstance(nxt, BaseException):  # defensive: __cause__/__context__ are not guaranteed to be exceptions
            stack.append(nxt)


def _classify_probe_error(exc: BaseException) -> str:
    """Return 'transient' (client-side blip; host likely alive) or 'hard' (host/misconfig down).

    Only the transient class must suppress the endpoint cooldown. Transient means a
    *client-side* socket-buffer / port-exhaustion blip on an otherwise healthy host —
    exactly WSAENOBUFS(10055), EADDRINUSE(10048) and WSAECONNABORTED(10053).

    Everything else is 'hard' and keeps today's cooldown behaviour: connection refused,
    DNS failure, read errors, AND connect-timeout. NOTE: on Windows a CLOSED localhost port
    surfaces as a connect-timeout (not ECONNREFUSED), so a connect-timeout is the primary
    "host down" signal here — it must NOT be treated as transient (that would lock out a
    genuinely dead endpoint and let a healthy fallback be skipped). See
    tests/test_probe_trigger.py::test_dead_head_walks_to_second, which models an unreachable
    host with a closed port and requires it to enter cooldown.
    """
    def _has_transient_errno(e: BaseException) -> bool:
        if getattr(e, 'errno', None) in _TRANSIENT_SOCKET_ERRNOS:
            return True
        if getattr(e, 'winerror', None) in _TRANSIENT_SOCKET_ERRNOS:
            return True
        # NewConnectionError / ConnectionError may wrap the OSError as a nested arg.
        for a in getattr(e, 'args', ()):
            if isinstance(a, BaseException):
                if getattr(a, 'errno', None) in _TRANSIENT_SOCKET_ERRNOS:
                    return True
                if getattr(a, 'winerror', None) in _TRANSIENT_SOCKET_ERRNOS:
                    return True
        return False

    # 1) Structured errno/winerror anywhere in the reachable chain (covers legacy/older urllib3).
    for e in _iter_probe_error_chain(exc):
        if _has_transient_errno(e):
            return 'transient'
    # 2) Textual fallback: urllib3 2.x carries "[Errno NNN]" only inside the formatted message.
    for e in _iter_probe_error_chain(exc):
        for a in getattr(e, 'args', ()):
            if isinstance(a, str) and len(a) <= 1000:
                m = _ERRNO_MSG_RE.search(a)
                if m and int(m.group(1)) in _TRANSIENT_SOCKET_ERRNOS:
                    return 'transient'
    # No transient socket errno anywhere → hard (refused / connect-timeout / DNS / read / ...).
    return 'hard'


# A1/A2 gate safety factor for server-reported context windows (n_ctx). llama.cpp rejects
# at roughly n_prompt >= n_ctx - n_predict_reserve, so a payload that provably exceeds
# this fraction of the reported window is a genuine overflow even when it fits the
# CONFIGURED max_input_tokens (drifted-window case — 2026-08-23 incident). Tunable;
# 0.95 gives margin without over-compressing.
_SERVER_CTX_SAFETY_FACTOR = 0.95

# ── Media auto-captioning single source of truth ────────────────────────────────
# Generalizes the image caption mechanism to audio + video so the single omni
# endpoint assigned to ``agent_priorities['caption']`` can transcribe/describe any
# modality. Referenced BARE inside APIRouter methods (these are module globals, not
# class attributes). The caption MODE stays the existing ``image_caption_mode``
# setting (unified media-caption gate) — no new persisted key.
_IMAGE_CAPTION_PROMPT = (
    'Describe this image in one concise sentence suitable for use as an alt-text description. '
    'Focus on key visual elements: objects, people, colors, layout, and any text visible.'
)
_AUDIO_CAPTION_PROMPT = (
    'Transcribe this audio verbatim. If it contains no speech, instead give one concise '
    'sentence describing the sound(s), speaker(s), and any spoken words you can hear.'
)
_VIDEO_CAPTION_PROMPT = (
    'Describe this video in one concise sentence: the scene, the main action, and any text '
    'or speech visible or audible. If the video is silent, describe only what is shown.'
)
_CAPTION_PROMPTS = {
    'image': _IMAGE_CAPTION_PROMPT,
    'audio': _AUDIO_CAPTION_PROMPT,
    'video': _VIDEO_CAPTION_PROMPT,
}
# Failure placeholder per modality (replaces the hard-coded '[Image]'). Also the
# sentinel the auto-gate CLEARS on re-caption (a failed placeholder must re-caption).
_CAPTION_PLACEHOLDERS = {'image': '[Image]', 'audio': '[Audio]', 'video': '[Video]'}
# Modality -> endpoint capability flag required by the caption-endpoint resolvers.
_CAPTION_CAPABILITY = {
    'image': 'vision_enabled',
    'audio': 'audio_enabled',
    'video': 'video_enabled',
}
# Absent-flag default PER MODALITY, used only by the DICT-READ fallback paths (chain
# head / Tier-4 global default) — NOT by the matched-registry getattr (whose field is
# always present, so its default is dead and is pinned False there for every modality).
# Risk R3 (the #1 silent bug): vision absent == capable (True, legacy); audio/video
# absent == NOT capable (False), because their dataclass flags default False. Copying
# vision's True default here would silently disable audio/video captioning for every
# non-omni endpoint.
_CAPTION_ABSENT_DEFAULT = {'image': True, 'audio': False, 'video': False}


def _retry_after_seconds(error: Exception) -> Optional[float]:
    """Parse a ``Retry-After`` header from an error's HTTP response, if present.

    Walks ``error`` then its wrapped ``.exception`` (the OAI backend stores the raw
    OpenAIError there — see :class:`agent_cascade.llm.base.ModelServiceError`), finds a
    ``.response``, and reads its ``Retry-After`` header — integer/float seconds or an
    RFC-7231 HTTP-date (seconds from now). Works with both httpx and requests header
    types by matching the key case-insensitively. Returns ``None`` when absent or
    unparseable; never raises so a malformed header cannot break retry backoff.
    """
    for candidate in (error, getattr(error, 'exception', None)):
        if candidate is None:
            continue
        headers = getattr(getattr(candidate, 'response', None), 'headers', None)
        if not headers:
            continue
        try:
            value = next((v for k, v in headers.items()
                          if str(k).lower() == 'retry-after'), None)
        except (AttributeError, TypeError):
            continue
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        try:
            return max(0.0, float(text))
        except ValueError:
            pass
        try:
            from datetime import datetime, timezone
            from email.utils import parsedate_to_datetime
            parsed = parsedate_to_datetime(text)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                delta = (parsed - datetime.now(timezone.utc)).total_seconds()
                return max(0.0, delta)
        except Exception:
            continue
    return None


class APIRouter:
    """
    Manages multi-endpoint API selection with priority-based fallback.

    The General Settings API (``default_llm_cfg``) is always available as the
    last-resort endpoint for every agent type.
    """

    def __init__(
        self,
        default_llm_cfg: dict,
        config_dir: Optional[str] = None,
        policy: Optional[RetryPolicy] = None,
    ):
        """
        Args:
            default_llm_cfg: The main LLM config from General Settings. This
                            is always the last-resort fallback and is never deleted.
            config_dir:     Directory holding the endpoint config. Defaults to project config/.
                            The file name is instance-scoped: ``api_endpoints.json`` in
                            single-instance mode, ``api_endpoints_<instance_id>.json`` when
                            ``AGENT_CASCADE_INSTANCE_ID`` is set (same rule as
                            ``pool_settings``). Pytest processes set a ``test_<pid>`` ID, so a
                            test can never open the live file.
                            NOTE: the test-only ``AGENT_CASCADE_TEST_CONFIG_DIR`` environment
                            variable takes precedence over this argument. That is deliberate
                            (test pools pass the real project-root config dir here, and the
                            env var must keep their writes confined), but it means a router
                            built under pytest does NOT write to ``config_dir``. In tests,
                            always redirect the env var instead of relying on the argument
                            (see ``tests/conftest.py``).
            policy:         RetryPolicy governing retry behavior. Controls both
                            per-endpoint max retries (endpoint_max_retries) and
                            backoff parameters (base_delay, max_delay, jitter_factor).
                            Falls back to POLICY_DEFAULT if not provided.
        """
        self.default_llm_cfg = default_llm_cfg
        self.policy = policy or POLICY_DEFAULT
        self.endpoints: Dict[str, APIEndpoint] = {}  # id → endpoint
        self.agent_priorities: Dict[str, List[str]] = {}  # agent_type → [endpoint_ids]
        # Per-bucket dirty flags so _save() bumps ONLY the revision of the bucket(s) that
        # actually changed: endpoint/priority mutations advance endpoints_revision; a
        # default_llm_cfg change advances settings_revision.
        self._dirty_endpoints = False
        self._dirty_llm_cfg = False
        self._agent_types_with_priorities: set = set(
        )  # Agent types with active endpoint priorities (gates Tier 3 last-successful fallback)
        # BUG_0570: agent types whose "Skipping Tier 3 fallback" debug note has already been
        # emitted this process. get_endpoint_chain is a hot path (runs on every LLM call), and
        # for a no-priorities agent with a last-successful endpoint the skip branch is a stable
        # config fact — so this set makes that log edge-triggered (once per state) instead of
        # level-triggered (every call, ~20-30/sec). Cleared whenever priorities change.
        self._tier3_skip_logged: set = set()
        self._lock = threading.Lock()
        self._pool = None  # Set externally by AgentPool when router is attached
        # BUG_0554: mailbox for VRAM restores deferred by media_gen so the caption pass can
        # run BEFORE the main model reloads (M -> MG -> Cap -> M). Keyed by instance name;
        # each entry is a zero-arg callback that replays media_gen's restore decision. Fired
        # by caption_media() on EVERY exit path (post-caption, skip, or exception) so a
        # deferred restore can never be stranded — see _fire_deferred_vram_restore.
        self._deferred_vram_restores: Dict[str, Callable[[], None]] = {}
        # BUG_0291 item 4: process-lifetime memo of sanity-probe skip lines already emitted,
        # keyed by (endpoint, reason) so the redundant per-acquisition DEBUG line logs once per reason.
        self._sanity_probe_logged: Dict[Tuple[str, str], bool] = {}

        # Register with the bypass-path gate so HTTP paths that skip
        # call_with_fallback (context detection, image_gen) can consult our
        # breakers. Weakref-based; no dispose hook needed.
        from agent_cascade.api_router_pkg import breaker_gate
        breaker_gate.register_router(self)

        # Lifecycle-aware endpoint scheduler for parallel agent management.
        # Acquires a slot at task submission time and holds it for the entire
        # agent lifecycle — prevents interleaving of LLM calls between agents.
        self.scheduler = EndpointScheduler()
        # Phase 3: Give scheduler a reference back to this router for endpoint resolution.
        self.scheduler._router_ref = self

        # Track the last successfully used endpoint config for automatic recovery.
        # When an agent's configured endpoints become unavailable, this provides
        # a validated fallback that previously succeeded (Tier 2 in fallback chain).
        self._last_successful_endpoint_cfg: Optional[Dict[str, Any]] = None

        # Rate limiting: track call timestamps per endpoint for rate limit enforcement.
        # api_base -> deque of timestamps (seconds since epoch) for efficient sliding window.
        self._endpoint_call_history: Dict[str, Deque[float]] = {}

        # Fleet-level shared rate limiter (token bucket + cooperative 429 cooldown)
        # keyed by normalized api_base; gated by settings.FLEET_RATE_LIMIT_ENABLED.
        self._fleet_limiter = FleetRateLimiter()

        # Cooldown tracking: (normalized_base, model) → last failure timestamp (epoch seconds).
        # Failed endpoints are skipped during cooldown to prevent hammering dead servers.
        # Keyed per-(base, model) so shared-base endpoints on one physical server are independent.
        self._endpoint_failure_times: Dict[Tuple[str, str], float] = {}

        # Deterministic failure tracking: (normalized_base, model) → consecutive count.
        # Counted in the per-endpoint except block of call_with_fallback; a non-deterministic
        # failure (network/timeout/5xx) resets the counter for that key. Key format MUST match
        # _endpoint_blacklist and the sanity-probe cache — all use normalize_api_base() + raw model.
        self._endpoint_deterministic_failures: Dict[Tuple[str, str], int] = {}

        # Blacklist: (normalized_base, model) → expiry timestamp (epoch seconds).
        # Set when the deterministic-failure counter reaches ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD;
        # blacklisted endpoints are skipped by get_endpoint_chain for ENDPOINT_BLACKLIST_SECONDS.
        self._endpoint_blacklist: Dict[Tuple[str, str], float] = {}

        # Per-physical-server circuit breaker state (normalized_base → breaker dict).
        # Tripped by SERVER_BUSY_LOADING signatures (503 / "Failed to load model ... failed
        # to start") — NOT by real per-model errors (404/400), which only set cooldown above.
        self._server_breakers: Dict[str, dict] = {}

        # Per-instance endpoint cursor for "kick to next endpoint" behavior (thread-safe via self._lock).
        self._instance_endpoint_position: Dict[str, int] = {}

        # Per-instance committed-endpoint marker — drives the sanity-probe trigger.
        # instance_name → (normalized_base, model) of the endpoint this instance last
        # COMMITTED to — i.e. a real call succeeded on it and established the connection.
        # This is the probe gate: while an instance holds a committed endpoint X, re-entry
        # into call_with_fallback (next turn OR engine retry) must NOT re-probe X — the probe
        # fires once per connection-establishment, not on a TTL. It replaces the old
        # TTL-based probe cache as the probe gate. Guarded by self._lock. Cleared when the
        # connection dies: on timeout (non-deterministic failure) and on success to a
        # DIFFERENT endpoint (the old connection is no longer in use). A deterministic
        # failure does NOT clear it — the endpoint is still reachable, just wrong for this
        # request, so re-probing it would be wasted HTTP.
        self._instance_committed_endpoint: Dict[str, Tuple[str, str]] = {}

        # Per-instance "currently held endpoint" marker, dedicated to last-released recording.
        # Distinct from _instance_committed_endpoint (which is the sanity-probe fast-path gate):
        # this one is written at ACQUIRE time so a yield/reacquire cycle whose LLM call never ran
        # still records the correct endpoint on release. Same tuple shape as
        # _instance_committed_endpoint: instance_name → (normalized_base, model). In-memory only,
        # guarded by self._lock. Popped on release/drop alongside the committed marker.
        self._instance_held_endpoint: Dict[str, Tuple[str, str]] = {}

        # Global "last active endpoint" — the endpoint ID (UUID) of the most recent
        # successful call by ANY agent. Unlike _instance_committed_endpoint (per-instance,
        # probe fast-path only), this is a single shared marker used for UNASSIGNED-agent
        # selection: when an agent has no endpoints of its own it picks up whatever was last
        # used by anyone (a child spawned via call_agent typically inherits the parent's).
        # In-memory only — NOT cleared by from_dict; after a config reload a stale ID simply
        # fails to match any enabled endpoint and degrades gracefully to Tier-4. Guarded by
        # self._lock (simple assignment inside the existing lock block — no compound RMW).
        self._last_active_endpoint: Optional[str] = None  # endpoint ID (UUID)

        # Last-released ENDPOINT preference (Tier 1.5 capability matching). Records an endpoint
        # ID (UUID). Written in TWO places (BUG_0532 sync): (1) release_slot_permit (the single
        # release funnel) — the most recently RELEASED holder's committed endpoint; and (2) on
        # every named LLM success, mirrored from _last_active_endpoint (see call_with_fallback
        # success path). Read in Tier 1.5 (for all agents) as `_last_released_endpoint or
        # _last_active_endpoint`, so released still takes precedence. The success-path mirror is
        # the invariant: after any named success the two markers hold the SAME endpoint ID, so
        # released is NEVER staler than active. (Previously released was written only on slot
        # release, so it froze whenever no slot-holder released — conc=-1 agents never hold one,
        # sticky slots live for a holder's whole run — and a frozen released value beat the fresher
        # active marker at Tier 1.5, handing opt-in agents a stale/foreign endpoint.) In-memory
        # only — NOT cleared by from_dict (same reasoning as _last_active_endpoint: after a reload
        # a stale ID simply fails to match any enabled endpoint and degrades gracefully to Tier-4).
        # Guarded by self._lock; both writes run under it, read inside get_endpoint_chain's
        # existing lock scope.
        self._last_released_endpoint: Optional[str] = None  # endpoint ID (UUID)

        # Persistence path — env var takes precedence for test isolation
        if os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR'):
            self._config_dir = Path(os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'])
        elif config_dir:
            self._config_dir = Path(config_dir)
        else:
            # Unified config dir (see agent_cascade.settings.resolve_config_dir): honors the
            # AGENT_CASCADE_CONFIG_DIR override, defaulting to the project config/ dir (the
            # config dir lives at project root, not workspace; settings.py reaches the same
            # dir from its own location).
            self._config_dir = settings.resolve_config_dir()
        # Instance-scoped like pool_settings: a named instance (and every pytest process,
        # via conftest's test_<pid> ID) gets api_endpoints_<id>.json and can never open the
        # single-instance file the live server uses (BUG_0296).
        self._config_path = api_endpoints_config_path(self._config_dir)

        # Load persisted config if available
        self._load()

    # ── Endpoint CRUD ────────────────────────────────────────────────────

    def add_endpoint(self, endpoint: APIEndpoint) -> str:
        """Add or update an endpoint. Returns the endpoint ID."""
        with self._lock:
            if not endpoint.id:
                endpoint.id = str(uuid.uuid4())
            self.endpoints[endpoint.id] = endpoint
            self._dirty_endpoints = True
            self._save()
            return endpoint.id

    @staticmethod
    def _cfg_identity(cfg: dict) -> Tuple[str, str]:
        """Normalized identity key ``(normalized_base, model)`` for a llm_cfg dict."""
        base = cfg.get('api_base') or cfg.get('model_server', '')
        return ((normalize_api_base(base) if base else ''), (cfg.get('model') or ''))

    def _endpoint_identity(self, ep: APIEndpoint) -> Tuple[str, str]:
        """Normalized identity key ``(normalized_base, model)`` for an APIEndpoint."""
        return (normalize_api_base(ep.api_base), ep.model or '')

    def _purge_endpoint_health_state(self, identities, api_bases,
                                     exclude_endpoint_id: Optional[str] = None) -> None:
        """Drop health/rate-limit/Tier-3/committed state keyed to endpoint identities.

        Caller MUST already hold ``self._lock``. Used by update_endpoint/remove_endpoint so
        a removed or edited endpoint (old and new identities) does not inherit stale
        blacklist/cooldown/failure counts, fleet limiter state, Tier-3 last-successful cfg,
        or per-instance committed/held markers — without wiping state still owned by a
        different surviving endpoint on the same identity or ``api_base``.
        """
        other_endpoints = [
            ep for ep_id, ep in self.endpoints.items()
            if ep_id != exclude_endpoint_id
        ]
        live_identities = {self._endpoint_identity(ep) for ep in other_endpoints}
        live_norm_bases = {
            normalize_api_base(ep.api_base) for ep in other_endpoints if ep.api_base
        }

        identities = set(identities) - live_identities
        if identities:
            for store in (self._endpoint_blacklist, self._endpoint_failure_times,
                          self._endpoint_deterministic_failures):
                for key in list(store):
                    if key in identities:
                        del store[key]
            if self._last_successful_endpoint_cfg is not None:
                if self._cfg_identity(self._last_successful_endpoint_cfg) in identities:
                    self._last_successful_endpoint_cfg = None
            for marker in (self._instance_committed_endpoint, self._instance_held_endpoint):
                for inst_name, key in list(marker.items()):
                    if key in identities:
                        del marker[inst_name]
        for base in api_bases:
            if not base:
                continue
            norm_base = normalize_api_base(base)
            if norm_base in live_norm_bases:
                continue
            for hist_key in list(self._endpoint_call_history):
                if normalize_api_base(hist_key) == norm_base:
                    del self._endpoint_call_history[hist_key]
            self._fleet_limiter.clear(base)

    def remove_endpoint(self, endpoint_id: str) -> bool:
        """Remove an endpoint by ID. Returns True if removed."""
        with self._lock:
            if endpoint_id not in self.endpoints:
                return False
            ep = self.endpoints[endpoint_id]
            identity = self._endpoint_identity(ep)
            endpoint_api_base = ep.api_base
            del self.endpoints[endpoint_id]

            # Clean up health/rate-limit/Tier-3/committed state for this endpoint identity.
            self._purge_endpoint_health_state({identity}, {endpoint_api_base})

            # Also clean up any agent_priorities referencing this endpoint
            for agent_type in list(self.agent_priorities.keys()):
                self.agent_priorities[agent_type] = [
                    eid for eid in self.agent_priorities[agent_type] if eid != endpoint_id
                ]
                # Remove empty lists and clean up tracking set
                if not self.agent_priorities[agent_type]:
                    del self.agent_priorities[agent_type]
                    self._agent_types_with_priorities.discard(agent_type)
                elif all(eid == USE_LAST_ENDPOINT for eid in self.agent_priorities[agent_type]):
                    # TODO 90: deleting the last REAL endpoint left a sentinel-only list. Same
                    # not-Tier-3-eligible rule as set_agent_priorities/_load — applied at this
                    # mutation site so the invariant holds without waiting for a save/reload.
                    self._agent_types_with_priorities.discard(agent_type)
            # BUG_0570: endpoint removal can leave an agent without real priorities, pushing it
            # into the Tier-3 skip branch — re-arm so its once-per-state note can re-fire.
            self._clear_tier3_skip_logging()
            self._dirty_endpoints = True
            self._save()
            return True

    def _reset_instance_cursors(self, reason: str) -> None:
        """Clear all per-instance endpoint cursors (stale positional indices invalidated by a config change).

        Caller MUST already hold self._lock — this helper does not take it.
        """
        if self._instance_endpoint_position:
            cleared = len(self._instance_endpoint_position)
            self._instance_endpoint_position.clear()
            logger.debug(
                f"[APIRouter] {reason} — reset {cleared} instance endpoint cursor(s) (stale positional cursors invalidated)."
            )

    def update_endpoint(self, endpoint_id: str, updates: dict) -> bool:
        """Partially update an existing endpoint. Returns True if found."""
        with self._lock:
            ep = self.endpoints.get(endpoint_id)
            if not ep:
                return False
            old_identity = self._endpoint_identity(ep)
            old_base = ep.api_base
            for k, v in updates.items():
                if hasattr(ep, k) and k != 'id':
                    setattr(ep, k, v)
            new_identity = self._endpoint_identity(ep)
            new_base = ep.api_base

            # Any endpoint mutation is an explicit config edit: clear health/Tier-3 state
            # tied to the old and new identities so the edited endpoint (or its replacement
            # identity) starts clean instead of inheriting a stale blacklist/cooldown.
            self._purge_endpoint_health_state(
                {old_identity, new_identity}, {old_base, new_base},
                exclude_endpoint_id=endpoint_id)

            # FIX (priority-swap cursor): any endpoint mutation (enable/disable toggle, api_base/
            # model change, ...) can change the tier chain an instance is rotating through — a stale
            # positional cursor would then point at the WRONG endpoint. Always-clear is safe and
            # idempotent: a reset cursor just means "re-try top priority," which is correct after
            # any endpoint change (mirrors the from_dict FIX-2a reset).
            self._reset_instance_cursors(
                f"[APIRouter.update_endpoint] Endpoint '{endpoint_id}' updated ({list(updates.keys())})")

            self._dirty_endpoints = True
            self._save()
            return True

    def get_endpoint(self, endpoint_id: str) -> Optional[APIEndpoint]:
        """Get a single endpoint by ID."""
        return self.endpoints.get(endpoint_id)

    def get_endpoint_by_name(self, name: str) -> Optional[APIEndpoint]:
        """Get the first endpoint whose human-friendly ``name`` matches.

        Endpoint names are NOT unique-enforced, so when more than one endpoint
        shares a name the FIRST match (insertion order) is returned and a warning
        is logged. Returns ``None`` when no endpoint has that name.
        """
        with self._lock:
            matches = [ep for ep in self.endpoints.values() if ep.name == name]
        if not matches:
            return None
        if len(matches) > 1:
            logger.warning(
                f"[APIRouter.get_endpoint_by_name] {len(matches)} endpoints share name "
                f"'{name}'; returning the first ({matches[0].id}). Names are not unique.")
        return matches[0]

    def list_endpoints(self) -> List[APIEndpoint]:
        """Return all endpoints in insertion order."""
        with self._lock:
            return list(self.endpoints.values())

    # ── Agent Priority Management ────────────────────────────────────────

    def _clear_tier3_skip_logging(self) -> None:
        """Re-arm the edge-triggered Tier-3 skip debug log (BUG_0570).

        Clears the set of agent types whose "Skipping Tier 3 fallback" note has already
        been emitted, so a later re-entry into the skip branch of get_endpoint_chain logs
        once more. Whole-set clear is deliberate and self-cleaning: any priority-config
        change is a reasonable point to re-surface a once-per-state config note.

        Caller MUST already hold self._lock — this helper does not take it.
        """
        self._tier3_skip_logged.clear()

    def set_agent_priorities(self, agent_type: str, endpoint_ids: List[str]):
        """
        Set the priority-ordered endpoint list for an agent type.

        Performs case-insensitive key normalization to prevent duplicate keys
        when frontend (PascalCase) and backend (lowercase) both update priorities.
        """
        with self._lock:
            # Normalize to canonical case (existing key or input as-is)
            canonical = self._normalize_agent_type(agent_type)

            # If normalized key differs from input and input exists, remove it to prevent duplicates
            if canonical != agent_type and agent_type in self.agent_priorities:
                del self.agent_priorities[agent_type]
                self._agent_types_with_priorities.discard(agent_type)

            # Validate that all IDs exist — EXCEPT the reserved last-active sentinel, which
            # is intentionally NOT a real endpoint (see USE_LAST_ENDPOINT). Without this
            # whitelist the live REST/WS save path strips it while from_dict preserves it, so
            # "Use Last Endpoint" would survive only via bulk save (save-path asymmetry).
            valid_ids = [eid for eid in endpoint_ids
                         if eid in self.endpoints or eid == USE_LAST_ENDPOINT]
            filtered_count = len(endpoint_ids) - len(valid_ids)

            if valid_ids:
                self.agent_priorities[canonical] = valid_ids
                # Only track as "configured" (Tier-3 / last-successful eligible) when the list holds at
                # least one REAL endpoint. A sentinel-only list ("Use Last Endpoint") has no real
                # endpoint, so adding it here would flip the Tier-3 gate in get_endpoint_chain
                # and make the agent last-successful eligible — diverging from the confirmed
                # no-assigned-slot behavior [last-active, default].
                if any(eid != USE_LAST_ENDPOINT for eid in valid_ids):
                    self._agent_types_with_priorities.add(canonical)  # Track that this agent type was configured
                else:
                    self._agent_types_with_priorities.discard(canonical)  # sentinel-only: not Tier-3 eligible
                logger.info(f"[APIRouter.set_agent_priorities] {canonical} → {valid_ids} "
                            f"({'filtered ' + str(filtered_count) + ' invalid IDs, ' if filtered_count else ''}"
                            f"canonical key: {canonical})")
            elif canonical in self.agent_priorities:
                del self.agent_priorities[canonical]
                self._agent_types_with_priorities.discard(canonical)
                # WARNING (not INFO): silently dropping a whole priority list is a real
                # config-loss event — the agent falls back to Tier-3/Tier-4 and the user
                # sees "old config" behavior. Surface it loudly so it is not missed.
                invalid_ids = [eid for eid in endpoint_ids if eid not in self.endpoints]
                logger.warning(f"[APIRouter.set_agent_priorities] ALL endpoint IDs invalid for "
                               f"'{agent_type}', priorities removed. Invalid IDs: {invalid_ids}")
            else:
                logger.debug(f"[APIRouter.set_agent_priorities] No action for {agent_type} "
                             f"(no valid IDs, no existing priorities)")

            # FIX (priority-swap cursor): the per-instance cursor is a POSITIONAL index into
            # the tier chain — reordering/replacing an agent's priority list invalidates every
            # stale positional cursor (it would point at the WRONG endpoint, or out of range if
            # the new chain is shorter). Reset ALL instance cursors under the lock so a live
            # reorder never leaves a dangling rotation behind (mirrors the from_dict FIX-2a reset).
            self._reset_instance_cursors(f"[APIRouter.set_agent_priorities] Priorities changed for '{canonical}'")

            # BUG_0570: priorities just changed — re-arm the edge-triggered Tier-3 skip log
            # so a no-priorities agent that re-enters the skip branch logs the note once more.
            self._clear_tier3_skip_logging()

            self._dirty_endpoints = True
            self._save()

    def get_agent_priorities(self, agent_type: str) -> List[str]:
        """Get the endpoint ID list for a specific agent type."""
        with self._lock:
            normalized = self._normalize_agent_type(agent_type)
            return list(self.agent_priorities.get(normalized, []))

    def _resolve_own_endpoints(
        self,
        agent_type: str,
    ) -> Tuple[List[Tuple[str, APIEndpoint]], bool]:
        """
        Resolve the agent's OWN enabled endpoints (Tier 1).

        Returns:
            (list of (endpoint_id, endpoint_obj) tuples, had_own_endpoints flag)
            The list contains only enabled endpoints from the agent's own priority
            config. Empty if the agent has none configured/enabled.
            had_own_endpoints indicates if agent_type had its own enabled endpoints.

        NOTE: Tier-2 caller inheritance was removed — every agent meters against its
        own resolved endpoint pool (single FIFO slot system). Agents without their own
        endpoints fall through to Tier 3 (last-successful) / Tier 4 (global default) in
        get_endpoint_chain, exactly like any other unconfigured agent.
        """
        # Normalize agent_type for case-insensitive lookup
        normalized_agent_type = self._normalize_agent_type(agent_type)

        # Agent-specific priorities — check for enabled endpoints
        result = []
        has_enabled_endpoints = False
        for eid in self.agent_priorities.get(normalized_agent_type, []):
            ep = self.endpoints.get(eid)
            if ep and ep.enabled:
                has_enabled_endpoints = True
                result.append((eid, ep))

        return result, has_enabled_endpoints

    def _endpoint_for_cfg(self, cfg: dict) -> Optional[APIEndpoint]:
        """Resolve the enabled endpoint matching *cfg* on normalized base + model."""
        base, model = self._cfg_identity(cfg)
        if not base:
            return None
        with self._lock:
            for ep in self.endpoints.values():
                if ep.enabled and normalize_api_base(ep.api_base) == base \
                        and (ep.model or '') == model:
                    return ep
        return None

    def get_preferred_endpoint_cfg(self, endpoint_id: Optional[str]) -> Optional[dict]:
        """Return *endpoint_id*'s cfg when it is eligible for a preferred prepend.

        Eligible means: exists, enabled, not blacklisted, not in cooldown. The returned
        cfg has the general max_input_tokens injected when the endpoint has no limit,
        mirroring Tier-1 chain construction. Shared by call_with_fallback and the
        inner-loop head helper so label and actual routing agree.
        """
        if not endpoint_id:
            return None
        now = time.time()
        with self._lock:
            ep = self.endpoints.get(endpoint_id)
            if ep is None or not ep.enabled:
                return None
            key = self._endpoint_identity(ep)
            if self._endpoint_blacklist.get(key, 0) > now:
                return None
            if ENDPOINT_COOLDOWN_SECONDS > 0 and ep.api_base:
                last_fail = self._endpoint_failure_times.get(key, 0)
                if (now - last_fail) < ENDPOINT_COOLDOWN_SECONDS:
                    return None
            cfg = ep.to_llm_cfg()
            general_limit = (self.default_llm_cfg or {}).get('max_input_tokens', 0)
            if ep.max_input_tokens <= 0 and general_limit > 0:
                cfg['max_input_tokens'] = general_limit
            return cfg

    def _instance_preferred_endpoint_id(self, instance_name: Optional[str]) -> Optional[str]:
        """Best-effort read of the instance's memoized preferred endpoint id."""
        if not instance_name or self._pool is None:
            return None
        try:
            inst = self._pool.get_instance(instance_name)
            pref = getattr(inst, '_preferred_endpoint_id', None) if inst is not None else None
            return pref if isinstance(pref, str) and pref else None
        except Exception:
            return None

    def _resolve_effective_chain_head(
        self,
        agent_type: str,
        instance_name: Optional[str] = None,
        preferred_endpoint_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Return the cfg the router will actually try first for this agent/instance.

        Mirrors call_with_fallback: chain head (rotated by the instance cursor when
        supplied), overridden by an eligible preferred endpoint when cursor <= 0.
        Returns None when no endpoint is configured (chain raises ValueError).
        """
        cursor = 0
        if instance_name:
            with self._lock:
                cursor = self._instance_endpoint_position.get(instance_name, 0)
        pref_id = preferred_endpoint_id
        if not pref_id and instance_name:
            pref_id = self._instance_preferred_endpoint_id(instance_name)
        if pref_id and cursor <= 0:
            pref_cfg = self.get_preferred_endpoint_cfg(pref_id)
            if pref_cfg is not None:
                return pref_cfg
        try:
            chain = self.get_endpoint_chain(agent_type, instance_name=instance_name)
        except ValueError:
            return None
        if chain:
            return chain[0]
        return None

    def _slot_info_for_endpoint_cfg(self, cfg: dict, concurrency_limit: int,
                                    endpoint: Optional[APIEndpoint] = None) -> dict:
        """Build the slot-info dict for an actual endpoint cfg + concurrency limit."""
        api_base = cfg.get('api_base') or cfg.get('model_server', '')
        if concurrency_limit == -1:
            return {
                'slot_key': None,
                'is_sequential': False,
                'concurrency_limit': -1,
                'api_base': api_base or None,
                'needs_slot': False,
            }
        slot_info = self.scheduler.get_slot_info(api_base, concurrency_limit)
        slot_info['api_base'] = api_base
        slot_info['needs_slot'] = True
        slot_info['model'] = cfg.get('model')
        slot_info['endpoint_name'] = getattr(endpoint, 'name', None)
        return slot_info

    def get_effective_concurrency(self, agent_type: str,
                                  instance_name: Optional[str] = None,
                                  preferred_endpoint_id: Optional[str] = None) -> int:
        """Return the concurrency limit of the endpoint the router will actually use next.

        Canonical chain/cursor/preferred-aware resolution shared with slot info and
        max-token resolution. Returns -1 when no endpoint config exists at all; 0 as the
        conservative sequential default when a default cfg is configured but no enabled
        registered endpoint matches it.
        """
        info = self.get_effective_slot_info(
            agent_type, instance_name=instance_name,
            preferred_endpoint_id=preferred_endpoint_id)
        return info.get('concurrency_limit', -1)

    def get_agent_slot_info(self, agent_class: str,
                            instance_name: Optional[str] = None,
                            preferred_endpoint_id: Optional[str] = None) -> dict:
        """Get the slot type that an agent_class would use (canonical resolver)."""
        return self.get_effective_slot_info(
            agent_class, instance_name=instance_name,
            preferred_endpoint_id=preferred_endpoint_id)

    def get_effective_slot_info(self, agent_class: str,
                                instance_name: Optional[str] = None,
                                preferred_endpoint_id: Optional[str] = None) -> dict:
        """Cursor/preferred-aware slot info for the endpoint the router will call next.

        Single canonical resolver: resolves the effective chain head (rotated by the
        per-instance cursor and optionally overridden by an eligible preferred endpoint),
        then matches only enabled endpoints on normalized base + model.
        """
        llm_cfg = self._resolve_effective_chain_head(
            agent_class, instance_name=instance_name,
            preferred_endpoint_id=preferred_endpoint_id)
        if llm_cfg is None:
            return {
                'slot_key': None,
                'is_sequential': False,
                'concurrency_limit': -1,
                'api_base': None,
                'needs_slot': False,
            }
        ep = self._endpoint_for_cfg(llm_cfg)
        concurrency = ep.concurrency_limit if ep is not None else 0
        return self._slot_info_for_endpoint_cfg(llm_cfg, concurrency, ep)


    def note_held_endpoint(self, agent_class: str, instance_name: Optional[str]) -> None:
        """Record the endpoint an instance is about to call as its currently-held endpoint.

        Best-effort bookkeeping for _last_released_endpoint: at acquire time we have a slot
        (hence an endpoint) but no completed LLM call yet. Written so release_slot_permit can
        record the correct endpoint after a yield/reacquire cycle whose LLM call never ran.
        Deliberately does NOT touch _instance_committed_endpoint (the sanity-probe fast-path
        gate). Never raises — bookkeeping must not break slot acquisition.
        """
        if not instance_name:
            return
        try:
            chain = self.get_endpoint_chain(agent_class, instance_name=instance_name)
            if not chain:
                return
            cfg = chain[0]
            base = cfg.get('api_base') or cfg.get('model_server') or ''
            model = cfg.get('model')
            if not base or not model:
                return
            key = (normalize_api_base(base), model)
            with self._lock:
                self._instance_held_endpoint[instance_name] = key
        except Exception:
            pass

    def _base_actively_held(self, base_key: tuple) -> bool:
        """True if ANY instance currently holds the SLOT for this (normalized_base, model).

        Used by the sanity-probe fast path: a base whose slot is held by some instance was
        just acquired, so under load a probe 'failure' against it is most likely a false
        negative (busy server mid-stream) — skip the probe instead of cooldown+demote.
        NOTE: this reflects SLOT ownership, not live reachability — the connection-death path
        clears _instance_committed_endpoint but leaves _instance_held_endpoint until the slot
        is released, so a just-dead base can still be reported held here. That is acceptable:
        the real call then hits the connection error and falls back without a spurious 60s
        cooldown (strictly better than the pre-fix false-negative demotion). Distinct from
        _instance_committed_endpoint, which is per-instance (only protects the SAME instance
        re-acquiring). Self-limiting: if nobody holds the base, the dict won't contain the key
        → no skip → normal probe. Acquires self._lock; do NOT call it while already holding
        self._lock.
        """
        with self._lock:
            held = getattr(self, '_instance_held_endpoint', {})
            return any(k == base_key for k in held.values())

    def _endpoint_id_for_key(self, base: str, model: str) -> Optional[str]:
        """Find the endpoint ID matching (normalized_base, model). Returns None if no match.

        MUST be called under self._lock (reads self.endpoints). First-match-wins semantics
        for duplicate (api_base, model) keys — consistent with Tier 1.5's pre-change behavior.
        """
        norm = normalize_api_base(base)
        for ep in self.endpoints.values():
            if ep.enabled and normalize_api_base(ep.api_base) == norm and ep.model == model:
                return ep.id
        return None

    def sync_sticky_slot(
        self,
        instance: 'AgentInstance',
        desired_key: Optional[str] = None,
        origin: str = 'sticky',
        target_cfg: Optional[dict] = None,
        concurrency_limit: Optional[int] = None,
    ) -> bool:
        """Keep an agent's lifecycle slot in sync with the endpoint it is about to call.

        The sticky assignment lives on the instance (``_slot_key`` / ``_slot_release``).
        This helper performs check-before-acquire — MANDATORY because SlotPool has no
        reentrant path: on the capacity-1 shared pool, an instance already in
        ``_running`` calling acquire() again self-deadlocks until the 300s timeout.

        Behavior per iteration of ``call_with_fallback`` (or a side-call):
          - desired key == held key           → sticky-keep (no-op fast path).
          - holding a slot, desired needs none → drop (fallback-back to conc>0/-1).
          - holding nothing / other pool,      → acquire at FIFO tail (blocking by design)
            desired needs a slot.

        Side-calls (``origin=sidecall:<path>``) are acquire-or-keep for their OWN pool:
        holding nothing → acquire at FIFO tail; holding the same key → sticky-keep. The
        one documented exception to "never drop": a side-call whose
        target is a DIFFERENT pool than the one held (e.g. a conc=0 shared-slot caption
        while holding a conc>0 per-base permit) must release the current slot and acquire
        the target — otherwise the HTTP would fire ungated. This is safe: the main call
        re-syncs at the next endpoint iteration and swaps back if needed. Release stays
        exclusively at lifecycle points for the STICKY slot itself; a side-call's cross-pool
        swap is a temporary borrow, not a drop.

        Args:
            instance: The AgentInstance whose sticky slot is being synced (must expose
                ``_state_lock``, ``_slot_key``, ``_slot_release``).
            desired_key: Slot key to sync against. When None, resolved from the
                instance's cursor-aware effective endpoint.
            origin: Log label for the event lines ("sticky" or "sidecall:<path>").
            target_cfg: Optional actual endpoint cfg the caller is about to use
                (call_with_fallback passes the currently attempted/preferred cfg so
                the slot matches the real call, not just the chain head).
            concurrency_limit: Concurrency limit for ``target_cfg`` (used with it).

        Returns:
            True if a slot is held after the call (or none was needed), False if the
            instance holds nothing and a slot was not needed.
        """
        if instance is None:
            return False

        agent_class = getattr(instance, 'agent_class', '') or ''
        inst_name = getattr(instance, 'instance_name', '') or 'unknown'

        # Resolve the desired key: an explicit target cfg is authoritative (actual
        # pending/preferred endpoint); otherwise explicit side-call key or cursor-aware
        # effective-endpoint resolution.
        if target_cfg is not None:
            resolved = self._resolve_sticky_target_for_cfg(target_cfg, concurrency_limit)
        else:
            resolved = self._resolve_sticky_target(agent_class, inst_name, desired_key)
        needs_slot = resolved['needs_slot']
        desired_key = resolved['desired_key']

        origin_suffix = f" origin={origin}" if origin and origin != 'sticky' else ''

        with instance._state_lock:
            held_key = getattr(instance, '_slot_key', None)
            held_release = getattr(instance, '_slot_release', None)

            # ── Sticky-keep: already holding exactly what is wanted. ──
            if desired_key is not None and held_key == desired_key and held_release is not None:
                logger.debug(f"[SLOTPOOL] instance={inst_name} pool={desired_key} "
                             f"action=sticky-keep waiters={self._pool_waiter_count(desired_key)}{origin_suffix}")
                return True

            # ── Side-calls: acquire-or-keep for their own pool. ──
            if origin.startswith('sidecall:') and desired_key is None:
                # Side-call target needs no slot — nothing to do, keep whatever is held.
                return True
            # Cross-pool side-call (e.g. conc=0 shared-slot caption while holding a
            # conc>0 per-base permit): the HTTP MUST be gated by the target pool, so
            # fall through to drop-before-acquire below. This is the documented
            # exception to "side-calls never drop" — without it the
            # caption would fire ungated, recreating the model-trashing window. The
            # main call re-syncs at the next endpoint iteration and swaps back if its
            # own pool differs (self-correcting round-trip).

            # ── Drop-before-acquire: release the old pool when it differs. ──
            # Capture the callback + key here; the actual drop happens BELOW, OUTSIDE this lock.
            # _drop_held_permit is idempotent (it re-checks and nullifies state under this lock)
            # and MUST be called without holding instance._state_lock: its release callback runs
            # outside the state lock because the pool condition may block and wake waiters, and
            # step 3 takes self._lock INSIDE instance._state_lock (the actual nesting order).
            old_key = None
            release_cb_old = None
            if held_release is not None and held_key != desired_key:
                old_key = held_key
                release_cb_old = held_release

            # ── No slot needed for the desired endpoint: stay slotless. ──
            # (The drop happens BELOW, OUTSIDE this lock — see note before _drop_held_permit.)

        # ── Cross-pool swap / fallback-back: release the old permit BEFORE acquiring the new one. ──
        # When the desired key differs from the held key, the old permit must be released first —
        # otherwise the instance holds TWO slots (one per pool), leaking capacity and violating
        # the single-permit invariant. Reached for: (a) main-call sync to a different conc>0 base,
        # (b) side-call cross-pool swap (e.g. caption on shared while holding per-base), and
        # (c) fallback-back to a slotless endpoint (desired needs no slot).
        #
        # IMPORTANT: this runs OUTSIDE instance._state_lock. _drop_held_permit invokes the pool
        # release callback unlocked (it may block on the waiters' condition) and then re-takes
        # instance._state_lock to nullify the captured state; holding the state lock across the
        # callback would stall the pool release and its waiters.
        if release_cb_old is not None:
            self._drop_held_permit(instance, inst_name, old_key, release_cb_old, origin)

        # Stay-slotless: the desired endpoint needs no slot — after dropping any held permit we
        # hold nothing (no acquire). Reached when desired_key is None or needs_slot is False.
        if desired_key is None or not needs_slot:
            return False

        return self._acquire_and_store_sticky_slot(instance, inst_name, agent_class, desired_key, resolved,
                                                   origin_suffix)

    def _resolve_sticky_target_for_cfg(
        self,
        cfg: dict,
        concurrency_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Resolve sticky-slot target info from an actual endpoint cfg/limit."""
        api_base = cfg.get('api_base') or cfg.get('model_server', '') or ''
        if concurrency_limit is None:
            ep = self._endpoint_for_cfg(cfg)
            concurrency_limit = ep.concurrency_limit if ep is not None else 0
        if concurrency_limit == -1:
            return {
                'needs_slot': False,
                'desired_key': None,
                'api_base': api_base,
                'concurrency_limit': -1,
            }
        slot_info = self.scheduler.get_slot_info(api_base, concurrency_limit)
        return {
            'needs_slot': bool(slot_info.get('slot_key')),
            'desired_key': slot_info.get('slot_key'),
            'api_base': api_base,
            'concurrency_limit': concurrency_limit,
        }

    def _resolve_sticky_target(
        self,
        agent_class: str,
        inst_name: str,
        desired_key: Optional[str],
    ) -> Dict[str, Any]:
        """Resolve the sticky-slot target for sync_sticky_slot (pure lookup).

        Returns a dict with keys ``needs_slot``, ``desired_key``, ``api_base`` and
        ``concurrency_limit`` describing the pool to sync against. When
        ``desired_key`` is None it is resolved from the instance's cursor-aware
        effective endpoint; an explicit key always means the caller has already
        determined a pool is involved (conc=0 shared or conc>0 base).
        """
        if desired_key is None:
            slot_info = self.get_effective_slot_info(agent_class, instance_name=inst_name)
            return {
                'needs_slot': bool(slot_info.get('needs_slot')),
                'desired_key': slot_info.get('slot_key'),
                'api_base': slot_info.get('api_base') or '',
                'concurrency_limit': slot_info.get('concurrency_limit', 0),
            }

        # An explicit key always means the caller has already determined a pool
        # is involved (conc=0 shared or conc>0 base). Recover this endpoint's real
        # concurrency from the instance's chain so scheduler.acquire() creates the
        # right capacity (shared slot → 1; conc>0 base → N).
        api_base = ''
        concurrency = 0
        try:
            for cfg in self.get_endpoint_chain(agent_class, instance_name=inst_name):
                cfg_base = cfg.get('api_base') or cfg.get('model_server', '')
                if not cfg_base:
                    continue
                with self._lock:
                    for ep in self.endpoints.values():
                        if ep.enabled and normalize_api_base(ep.api_base) == normalize_api_base(cfg_base) \
                                and ep.model == cfg.get('model'):
                            if (desired_key == '_shared_sequential_slot_' and ep.concurrency_limit == 0) or \
                                    (desired_key != '_shared_sequential_slot_'
                                     and normalize_api_base(ep.api_base) == desired_key):
                                api_base = cfg_base
                                concurrency = ep.concurrency_limit
                            break
        except Exception:
            logger.debug(
                'Failed to recover endpoint concurrency for explicit key '
                f"(instance={inst_name}, desired_key={desired_key})",
                exc_info=True,
            )
        return {
            'needs_slot': True,
            'desired_key': desired_key,
            'api_base': api_base,
            'concurrency_limit': concurrency,
        }

    def _acquire_and_store_sticky_slot(
        self,
        instance: 'AgentInstance',
        inst_name: str,
        agent_class: str,
        desired_key: str,
        resolved: Dict[str, Any],
        origin_suffix: str,
    ) -> bool:
        """Acquire the sticky slot at the FIFO tail and store the new permit.

        Called by sync_sticky_slot after any old permit has been released (its
        drop-fallback line logged there); if that release had raised we would have
        re-raised before reaching here. Acquire is OUTSIDE the state lock.

        Bounded by REACQUIRE_TIMEOUT: a merely-busy pool must not cost the full
        QUEUE_WAIT_TIMEOUT on the critical path of an LLM call — on timeout we fall through to
        endpoint fallback instead of stalling 300s.
        """
        release_cb = self.scheduler.acquire(
            api_base=resolved['api_base'] or desired_key,
            concurrency_limit=resolved['concurrency_limit'],
            instance_name=inst_name,
            agent_class=agent_class,
            pool=self._pool,
            timeout=REACQUIRE_TIMEOUT,
        )

        # Store the new permit under the state lock. The check-before-acquire above ran
        # OUTSIDE this lock, so a concurrent post-yield restore (SlotLifecycleMixin
        # .reacquire_for, e.g. the Security guard returning the caller's slot) can store
        # its own permit in the window while this acquire was blocked in the FIFO. That
        # restore is now atomic too, but "atomic" only means it cannot race ITSELF — the
        # overwrite here would still orphan whichever permit lost. So re-check under the
        # lock and drop OUR acquire if a permit landed first: never hold two permits on
        # one instance (single-permit invariant), never orphan one.
        with instance._state_lock:
            already_held = getattr(instance, '_slot_release', None) is not None
            if not already_held:
                instance._slot_release = release_cb
                instance._slot_key = desired_key

        if already_held:
            # Release OUTSIDE the state lock — the pool's condition may wake waiters.
            try:
                if release_cb is not None:
                    release_cb()
            except Exception:
                logger.error(f"[SLOTPOOL] instance={inst_name} pool={desired_key} "
                             f"action=acquire-grant-drop reason='permit already held' — releasing "
                             f"the just-acquired permit FAILED; the pool may stay held", exc_info=True)
            logger.warning(f"[SLOTPOOL] instance={inst_name} pool={desired_key} "
                           f"action=acquire-grant-drop reason='permit already held' — a concurrent "
                           f"restore stored its permit first; released this acquire instead of "
                           f"overwriting it")
            return True

        logger.debug(f"[SLOTPOOL] instance={inst_name} pool={desired_key} "
                     f"action=acquire-grant waiters={self._pool_waiter_count(desired_key)}{origin_suffix}")
        return True

    def _drop_held_permit(self, instance: 'AgentInstance', inst_name: str, old_key: str,
                          release_cb_old: Callable[[], None], origin: str) -> None:
        """Release a held sticky permit (nullify-after-success, LEAK #6).

        Used by both sync_sticky_slot drop paths (stay-slotless and cross-pool swap).
        The caller captured ``release_cb_old`` while reading the instance's held state, but
        that read may be stale by the time we get here — a concurrent side-call (e.g. caption /
        image_gen on the shared conc=0 slot) or a lifecycle release could have already dropped
        it. So this is IDEMPOTENT:

          1. Under ``instance._state_lock``: re-check that THIS exact callback is still held;
             if not, return without releasing or clearing (nothing was held).
          2. Invoke the captured callback OUTSIDE the state lock — the pool's condition may block
             on waiters, so holding the state lock across it would deadlock.
          3. On success ONLY: re-acquire the lock and nullify ``_slot_release``/``_slot_key`` +
             clear the committed-endpoint probe fast-path marker, guarded by a second identity
             re-check (the callback could have been replaced by a concurrent acquire in the
             meantime). The connection this permit gated is dead, so the next acquisition must
             re-probe rather than skip against a dead endpoint.

        ``self._lock`` is taken INSIDE ``instance._state_lock`` here (step 3 marker pops); the
        actual nesting is ``instance._state_lock → self._lock``, never the reverse. The release
        callback itself runs OUTSIDE ``instance._state_lock`` because the pool condition may
        block and wake waiters. This method MUST be called WITHOUT already holding
        ``instance._state_lock`` — sync_sticky_slot releases it before calling here for that
        reason.

        Nullify-after-success (LEAK #6): if the callback raises, `_slot_release`/`_slot_key` and
        the committed-endpoint marker are left in place so a later release point (dismiss /
        stop_session / the run-finally) can retry the same callback; re-raising still prevents
        the caller from proceeding ungated. The identity re-check in step 3 is
        mandatory — without it we could nullify a permit that a concurrent path just re-acquired.
        """
        with instance._state_lock:
            if instance._slot_release is not release_cb_old:
                # A concurrent drop/release already cleared this permit — nothing to do.
                return False

        try:
            release_cb_old()
        except Exception as e:
            logger.error(
                f"[SLOTPOOL] instance={inst_name} pool={old_key} "
                f"action=drop-fallback waiters={self._pool_waiter_count(old_key)} "
                f"release_error={e}",
                exc_info=True,
            )
            raise  # permit left in place — a later release point can retry it

        # Success only: nullify state + clear the marker, guarded by an identity
        # re-check (the callback could have been replaced by a concurrent acquire).
        with instance._state_lock:
            if instance._slot_release is release_cb_old:
                instance._slot_release = None
                instance._slot_key = None
                # The sticky slot is being released — any committed endpoint for this
                # instance is no longer a live connection. Clear the probe fast-path
                # marker so the next acquisition re-probes instead of skipping against
                # a dead connection. inst_name is always populated by sync_sticky_slot
                # (via `or 'unknown'`), but guard anyway: the dict key must match the
                # exact instance_name used when the marker was set.
                if inst_name:
                    with self._lock:
                        self._instance_committed_endpoint.pop(inst_name, None)
                        # Also clear the acquire-time held-endpoint marker (last-released
                        # bookkeeping): this permit is being dropped, so the endpoint it gated
                        # is no longer held. Popped alongside the committed marker above.
                        self._instance_held_endpoint.pop(inst_name, None)

        logger.debug(f"[SLOTPOOL] instance={inst_name} pool={old_key} "
                     f"action=drop-fallback waiters={self._pool_waiter_count(old_key)}" +
                     (f" origin={origin}" if origin and origin != 'sticky' else ''))

    def _pool_waiter_count(self, slot_key: Optional[str]) -> int:
        """Snapshot the waiter count for a pool (short critical section)."""
        if not slot_key:
            return 0
        try:
            with self.scheduler._lock:
                pool = self.scheduler._pools.get(slot_key)
                return len(pool._waiters) if pool else 0
        except Exception:
            return 0

    # ── LLM Config Resolution ────────────────────────────────────────────

    def get_llm_config(self, agent_type: str) -> dict:
        """
        Returns the highest-priority *enabled* endpoint config for the given
        agent type. Falls back to ``default_llm_cfg`` if no custom endpoints
        are configured or all are disabled.

        Args:
            agent_type: The agent type to resolve config for
        """
        chain = self.get_endpoint_chain(agent_type)
        if chain:
            return chain[0]
        return copy.deepcopy(self.default_llm_cfg)

    def get_effective_max_tokens(self, agent_type: str,
                                  instance_name: Optional[str] = None,
                                  preferred_endpoint_id: Optional[str] = None) -> int:
        """Return the effective max_input_tokens for the endpoint actually selected next.

        Uses the same canonical chain/cursor/preferred resolution as slot and call
        routing so the limit agrees with the endpoint the call will land on. The
        per-endpoint value wins; otherwise the general default limit is used; 0 means
        no configured limit.
        """
        cfg = self._resolve_effective_chain_head(
            agent_type, instance_name=instance_name,
            preferred_endpoint_id=preferred_endpoint_id)
        with self._lock:
            general_limit = (self.default_llm_cfg or {}).get('max_input_tokens', 0)
        if cfg is not None:
            val = cfg.get('max_input_tokens', 0)
            if isinstance(val, int) and val > 0:
                return val
        return general_limit if isinstance(general_limit, int) and general_limit > 0 else 0


    def _normalize_agent_type(self, agent_type: str) -> str:
        """
        Normalize agent_type for case-insensitive lookup.

        Frontend stores priorities with PascalCase keys (e.g., "Coder", "Security")
        while backend uses lowercase during streaming (e.g., "coder", "security").
        This method performs case-insensitive lookup to ensure live updates work.

        Returns the canonical key from agent_priorities if found, otherwise returns
        the canonical form from CANONICAL_AGENT_TYPES or the original agent_type.

        CONTRACT: Must be called under self._lock to prevent concurrent modification.
        """
        # Strip whitespace before processing
        if not agent_type:
            return agent_type

        agent_type = agent_type.strip()
        if not agent_type:
            return agent_type

        agent_type_lower = agent_type.lower()

        # Take a snapshot of keys to prevent concurrent modification issues
        existing_keys_snapshot = list(self.agent_priorities.keys())

        # Try exact match first (fastest path)
        if agent_type in self.agent_priorities:
            return agent_type

        # Case-insensitive fallback - check existing keys first
        for key in existing_keys_snapshot:
            if key.lower() == agent_type_lower:
                return key

        # If no match found, return the canonical form
        # This ensures consistent behavior across restarts regardless of source ordering
        return CANONICAL_AGENT_TYPES.get(agent_type_lower, agent_type)

    def get_endpoint_chain(
        self,
        agent_type: str,
        allocated_tokens: Optional[int] = None,
        instance_name: Optional[str] = None,
    ) -> List[dict]:
        """
        Returns an ordered list of LLM configs to try for the given agent type:
          1. Agent-specific endpoints (priority order, enabled only) — Tier 1
          2. Last active endpoint (most recent successful call by any agent) — Tier 1.5.
             Leads the chain for UNASSIGNED agents; for ASSIGNED agents it is inserted at the
             USE_LAST_ENDPOINT sentinel's configured position among the agent's own Tier-1
             configs (end of Tier 1 when the sentinel is absent), BEFORE the Tier-4 default
             (deduped against Tier-1). See BUG_0703.
          3. Last successful endpoint (if available and validated) — Tier 3
          4. General Settings default (always last) — Tier 4

        Priority order is preserved as configured by the user. Images are captioned
        upstream so any endpoint in the chain can handle them without reordering,
        ensuring the admin's preferred endpoint always gets tried first.

        When ``instance_name`` is provided, the returned chain is rotated to start
        from that instance's tracked cursor position (see :meth:`advance_instance_endpoint`).
        This enables "kick to next endpoint" — after inner-loop detection, retries
        skip past endpoints that already failed instead of starting from index 0.

        NOTE: There is no caller-inheritance tier. Every agent resolves through its own
        Tier 1 → Tier 1.5 (last-active) → Tier 4 chain (single FIFO slot system). Per TODO 90
        (Scope B), an UNCONFIGURED agent uses the global last-active tier ONLY when it has opted in
        via the USE_LAST_ENDPOINT sentinel; otherwise it falls straight to the global default_llm_cfg
        (Tier 4). Tier 3 (last-successful) applies only to agent types that ever had a REAL endpoint
        configured — a sentinel-only "Use Last Endpoint" list does not qualify.

        Args:
            agent_type: The type of agent requesting endpoints
            allocated_tokens: Optional - the agent's allocated context size in tokens.
                            Retained for API compatibility; it does NOT alter endpoint
                            selection or inflate any cfg's max_input_tokens (see Tier-1 note below).
            instance_name:  Optional - when provided, rotates chain starting from
                          this instance's tracked cursor position (per-instance memory).
        """
        chain, _tier4_appended = self._build_endpoint_chain(
            agent_type,
            allocated_tokens=allocated_tokens,
            instance_name=instance_name,
        )
        return chain

    def _build_endpoint_chain(
        self,
        agent_type: str,
        allocated_tokens: Optional[int] = None,
        instance_name: Optional[str] = None,
    ) -> Tuple[List[dict], bool]:
        """Build the endpoint chain and report whether Tier-4 default was appended."""
        # Read general_limit inside lock scope for thread safety (same pattern as get_effective_max_tokens)
        general_limit = 0
        endpoint_configs = []
        tier4_appended = False

        # Agent-specific endpoints — under lock to prevent RuntimeError from concurrent dict modification
        with self._lock:
            defaults = self.default_llm_cfg or {}
            general_limit = defaults.get('max_input_tokens', 0)

            own_endpoints, _had_own = self._resolve_own_endpoints(agent_type)

            # Normalize for downstream checks
            normalized_agent_type = self._normalize_agent_type(agent_type)

            # Build configs from the agent's own (Tier 1) endpoints
            for eid, ep in own_endpoints:
                cfg = ep.to_llm_cfg()

                # Apply token limits and dynamic adjustment
                ep_limit = ep.max_input_tokens
                if ep_limit <= 0 and general_limit > 0:
                    cfg['max_input_tokens'] = general_limit

                # NOTE: max_input_tokens is intentionally left as the endpoint's TRUE
                # configured limit. It is consumed as ground truth by the A1/A2 gate
                # (context-exceeded classification) and the client-side pre-check in
                # llm/base.py. The chain-head allocation must NOT inflate it — doing so
                # blinded both layers when an agent failed over to a smaller endpoint
                # (see reports/fallback-compression-misclass-investigation.md).
                endpoint_configs.append(cfg)

            # Tier 1.5: Last-active-endpoint fallback — the GLOBAL endpoint most
            # recently used successfully by ANY agent (_last_released_endpoint / _last_active_endpoint).
            # Fires for:
            #   * UNASSIGNED agents that OPTED IN via the USE_LAST_ENDPOINT sentinel (TODO 90 Scope B):
            #     it LEADS the chain — the agent inherits whatever the parent (or anyone) just used. No
            #     instance_name is required to look it up. An unassigned agent WITHOUT the sentinel
            #     skips this tier entirely and falls straight to the Tier-4 global default.
            #   * ASSIGNED agents: it is inserted at the USE_LAST_ENDPOINT sentinel's configured
            #     position among the agent's own Tier-1 configs (end of Tier 1 when the sentinel is
            #     absent), so once the endpoints configured before it are exhausted the endpoint that
            #     "just worked" is tried in the admin's intended order (BUG_0703).
            # Maps the stored endpoint ID (UUID) back to an ENABLED endpoint in self.endpoints via
            # O(1) dict lookup. On no match (endpoint removed/disabled by a UI reload) the tier logs
            # a WARN and Tier-4 remains the last resort. Read-only w.r.t. the markers — no writes.
            # NOTE: distinct from _instance_committed_endpoint, retained solely as the per-instance
            # probe fast-path gate (skip re-probing a live connection).
            #
            # Capability matching: we hand the agent the last-used/last-released endpoint directly.
            # We do NOT first-fit to an arbitrary free endpoint when that pool is saturated — that
            # could route a text-only agent onto a vision/multimodal API whose /models probe fails.
            # When the pool IS saturated the scheduler queues the agent FIFO on it; the Tier-4 global
            # default (appended below) remains the ultimate fallback.
            #
            # Duplicate suppression (both required): _is_default skips the case where the last-active
            # endpoint IS the Tier-4 default; _already skips the case where it is one of the agent's
            # own Tier-1 entries (endpoint_configs currently holds only those). Both compare normalized
            # (api_base, model) so the chain never carries a duplicate.
            #
            # TODO 90 (Scope B): Tier 1.5 is now an EXPLICIT opt-in for UNASSIGNED agents. An
            # unassigned agent with NO sentinel falls straight to the global default (Tier 4),
            # no longer auto-inheriting the last-active marker. Selecting USE_LAST_ENDPOINT in the
            # per-agent selector restores the old [last-active, default] behavior. ASSIGNED agents
            # (endpoint_configs non-empty) keep their existing auto-T1.5 insertion. endpoint_configs
            # above holds only ENABLED Tier-1 endpoints, so an agent whose sole assignment is a
            # DISABLED real endpoint (and has no sentinel) is treated as unassigned → [default].
            wants_last_active = USE_LAST_ENDPOINT in self.agent_priorities.get(normalized_agent_type, [])
            _la_id = self._last_released_endpoint or self._last_active_endpoint
            if _la_id is not None and (wants_last_active or endpoint_configs):
                _la_ep = self.endpoints.get(_la_id)  # O(1) dict lookup by ID
                if _la_ep is not None and _la_ep.enabled:
                    # Skip if the last-active endpoint IS the Tier-4 default (same base+model):
                    # it would otherwise be appended here AND again as the default below.
                    _default_cfg = self.default_llm_cfg or {}
                    _is_default = (normalize_api_base(
                        _default_cfg.get('api_base') or _default_cfg.get('model_server', '')) == normalize_api_base(_la_ep.api_base) and
                                   _default_cfg.get('model') == _la_ep.model)
                    # Skip if this endpoint is already one of the agent's Tier-1 entries (dedup).
                    _already = any(
                        normalize_api_base(c.get('api_base') or c.get('model_server', '')) == normalize_api_base(_la_ep.api_base)
                        and c.get('model') == _la_ep.model
                        for c in endpoint_configs
                    )
                    if not _is_default and not _already:
                        # ── Tier 1.5: use the last-released/last-active endpoint directly ─────────────
                        # When saturated, the scheduler queues the agent on that endpoint's pool (FIFO).
                        # We do NOT first-fit to an arbitrary free endpoint — that can route a text-only
                        # agent to a vision/multimodal API. The Tier-4 global default is appended below.
                        cfg = copy.deepcopy(_la_ep.to_llm_cfg())
                        ep_limit = _la_ep.max_input_tokens
                        if ep_limit <= 0 and general_limit > 0:
                            cfg['max_input_tokens'] = general_limit
                        # max_input_tokens kept as the endpoint's TRUE limit (see Tier-1 note).
                        # BUG_0703: position-aware Tier 1.5 — place the last-active endpoint at the
                        # sentinel's configured position among the agent's real Tier-1 endpoints.
                        # No sentinel (assigned-agent auto-T1.5, or sentinel after all reals) →
                        # _idx == len(endpoint_configs) == append (today's behavior).
                        _idx = 0
                        for _eid in self.agent_priorities.get(normalized_agent_type, []):
                            if _eid == USE_LAST_ENDPOINT:
                                break
                            _e = self.endpoints.get(_eid)
                            if _e is not None and _e.enabled:  # mirrors _resolve_own_endpoints' filter
                                _idx += 1
                        # Clamp is defensive-only: the index scan and _resolve_own_endpoints run
                        # under the same lock with the same enabled filter, so _idx can never
                        # overshoot. Kept as cheap insurance against future divergence.
                        endpoint_configs.insert(min(_idx, len(endpoint_configs)), cfg)
                elif not endpoint_configs:
                    # Stale ID / disabled endpoint — warn ONLY when the agent actually depends on
                    # Tier 1.5 (its Tier-1 list is empty). For an ASSIGNED agent with its own
                    # endpoints a stale global marker is irrelevant noise (it uses its own Tier-1
                    # chain), so stay silent. "degrading to Tier 3/4" is accurate here because the
                    # agent has no Tier-1 to fall back on.
                    logger.warning(
                        f"[APIRouter] Tier 1.5: stale endpoint ID '{_la_id}' for {agent_type}/{instance_name} "
                        f"— no enabled endpoint match, degrading to Tier 3/4"
                    )

            # Tier 3: Last successful endpoint fallback — only for agents that ever had priorities configured
            if not endpoint_configs and self._last_successful_endpoint_cfg is not None:
                if normalized_agent_type not in self._agent_types_with_priorities:
                    # Edge-triggered (BUG_0570): get_endpoint_chain runs on every LLM call and
                    # this skip is a stable config fact, not a per-call event — log it once per
                    # agent-type state instead of flooding the debug stream. Re-armed by
                    # _clear_tier3_skip_logging whenever priorities change.
                    if normalized_agent_type not in self._tier3_skip_logged:
                        logger.debug(
                            f"[APIRouter] Skipping Tier 3 fallback for '{normalized_agent_type}' (no priorities configured)"
                        )
                        self._tier3_skip_logged.add(normalized_agent_type)
                else:
                    last_success_cfg = self._last_successful_endpoint_cfg
                    # Validate last successful endpoint still exists, is enabled, and matches
                    # the full endpoint identity (normalized base + model + api_key). An old
                    # model/key must not be offered against an edited endpoint.
                    api_base = last_success_cfg.get('api_base') or last_success_cfg.get('model_server', '')
                    last_model = last_success_cfg.get('model') or ''
                    last_api_key = last_success_cfg.get('api_key') or ''
                    for ep in self.endpoints.values():
                        if (normalize_api_base(ep.api_base) == normalize_api_base(api_base)
                                and (ep.model or '') == last_model
                                and (ep.api_key or '') == last_api_key
                                and ep.enabled):
                            cfg = copy.deepcopy(last_success_cfg)
                            ep_limit = ep.max_input_tokens
                            if ep_limit <= 0 and general_limit > 0:
                                cfg['max_input_tokens'] = general_limit

                            # max_input_tokens kept as the endpoint's TRUE limit (see Tier-1 note).
                            endpoint_configs.append(cfg)
                            logger.debug(f"[APIRouter] Using Tier 3 fallback for '{normalized_agent_type}': {api_base}")
                            break

            # Per-instance cursor rotation: rotate the NON-default tier list from the tracked
            # position BEFORE cooldown/blacklist filtering. Positional cursors index the
            # configured tier list; rotating after filtering would shift indices and skip
            # endpoints that were originally before the cursor.
            single_tier_cursor_flip = False
            if instance_name:
                cursor = self._instance_endpoint_position.get(instance_name, 0)
                if len(endpoint_configs) > 1:
                    effective_cursor = cursor % len(endpoint_configs)
                    if effective_cursor > 0:
                        endpoint_configs = (endpoint_configs[effective_cursor:]
                                            + endpoint_configs[:effective_cursor])
                elif len(endpoint_configs) == 1 and cursor > 0:
                    # Single non-default endpoint + advanced cursor: once Tier-4 default is
                    # appended below (if distinct), flip so failover actually moves off the
                    # failing/looping endpoint.
                    single_tier_cursor_flip = True

            # Filter out endpoints currently in cooldown period.
            # Default endpoint is appended after filtering, so it's always available as last resort.
            # NOTE: Already under self._lock from outer scope — read _endpoint_failure_times directly.
            if ENDPOINT_COOLDOWN_SECONDS > 0 and endpoint_configs:
                now = time.time()
                filtered_configs = []
                skipped_count = 0
                for cfg in endpoint_configs:
                    cfg_base = cfg.get('api_base') or cfg.get('model_server', '')
                    cooldown_key = (normalize_api_base(cfg_base), cfg.get('model', ''))
                    # Skip blacklisted endpoints — takes precedence over cooldown.
                    # Pure dict lookup under the already-held self._lock; no network calls.
                    blacklist_expiry = self._endpoint_blacklist.get(cooldown_key, 0)
                    if blacklist_expiry > now:
                        skipped_count += 1
                        logger.debug(f"[APIRouter] Skipping endpoint '{cfg.get('model', 'unknown')}' @ {cfg_base} "
                                     f"(blacklisted for {int(blacklist_expiry - now)}s more)")
                        continue
                    last_fail = self._endpoint_failure_times.get(cooldown_key, 0)
                    if cfg_base and (now - last_fail) < ENDPOINT_COOLDOWN_SECONDS:
                        skipped_count += 1
                        logger.debug(f"[APIRouter] Skipping endpoint '{cfg.get('model', 'unknown')}' @ {cfg_base} "
                                     f"in cooldown ({ENDPOINT_COOLDOWN_SECONDS - int(now - last_fail)}s remaining)")
                    else:
                        filtered_configs.append(cfg)
                if skipped_count > 0:
                    endpoint_configs = filtered_configs if filtered_configs else []
                    logger.debug(f"[APIRouter] Endpoint cooldown: skipped {skipped_count} endpoint(s), "
                                f"{len(endpoint_configs)} available for '{normalized_agent_type}'")

            # Tier 4: append the global default as last resort only when it is configured
            # (non-empty) and not already represented in the surviving chain (normalized
            # base + model, deduping against Tier-1/1.5/3 entries).
            if self.default_llm_cfg:
                default_cfg = copy.deepcopy(self.default_llm_cfg)
                # Guarantee the cfg carries max_input_tokens (mirrors the Tier-1 injection above):
                # a keyless/0 limit would otherwise reach llm/base.py's pre-check and silently
                # cap at DEFAULT_MAX_INPUT_TOKENS, and make the router's context-exceeded gate
                # treat every server-side 400 as "unknown limit" (never compress). Injecting the
                # general limit or 0 keeps behavior explicit.
                if not isinstance(default_cfg.get('max_input_tokens'), int) or default_cfg['max_input_tokens'] <= 0:
                    default_cfg['max_input_tokens'] = general_limit if general_limit > 0 else 0
                default_identity = self._cfg_identity(default_cfg)
                if not any(self._cfg_identity(cfg) == default_identity for cfg in endpoint_configs):
                    endpoint_configs.append(default_cfg)
                    tier4_appended = True

            if single_tier_cursor_flip and tier4_appended and len(endpoint_configs) == 2:
                endpoint_configs = [endpoint_configs[1], endpoint_configs[0]]

            # NOTE: every cfg in the returned chain carries an int max_input_tokens
            # (injected above for Tier-4; set by to_llm_cfg() for tiers 1/3). The default's
            # limit is intentionally NOT inflated with allocated_tokens (see Tier-1 note above).

        # Validate: no endpoint configured at all
        if not endpoint_configs:
            raise ValueError(f"No LLM endpoint configured for agent type '{agent_type}'. "
                             f"Set endpoints in General Settings or assign endpoints to this agent type.")

        # Validate: only config available is incomplete (missing both api_base and model)
        if len(endpoint_configs) == 1:
            only_cfg = endpoint_configs[0]
            has_api_base = bool(only_cfg.get('api_base') or only_cfg.get('model_server'))
            has_model = bool(only_cfg.get('model'))
            if not has_api_base and not has_model:
                raise ValueError(
                    f"No usable LLM endpoint configured for agent type '{agent_type}'. "
                    f"Configure api_base and model in General Settings or assign endpoints to this agent type.")

        # Validate: at least one config in the chain has required fields (multi-config case)
        if endpoint_configs:
            has_valid = any(bool(cfg.get('api_base') or cfg.get('model_server')) for cfg in endpoint_configs)
            if not has_valid:
                raise ValueError(f"No usable LLM endpoint configured for agent type '{agent_type}'. "
                                 f"All endpoints in the fallback chain are missing api_base. "
                                 f"Configure endpoints in General Settings or assign endpoints to this agent type.")

        return endpoint_configs, tier4_appended

    # ── Pre-allocation Sanity Probe ───────────────────────────────
    # Lightweight reachability and auth check via GET /models. Does NOT validate
    # model readiness or call-shape compatibility. The probe runs OUTSIDE
    # get_endpoint_chain: that method holds self._lock for its entire body, so
    # any network call inside it would block every other thread needing the lock
    # (deadlock risk). Instead, probes run LAZILY inline in call_with_fallback's endpoint
    # loop (at most one per fresh acquisition); pre_validate_endpoint_chain() is the same
    # gate applied to a whole chain.

    def _sanity_probe(self, endpoint_cfg: dict) -> Tuple[bool, bool]:
        """Lightweight probe: checks endpoint reachability and auth via a fast GET /models.

        Does NOT issue chat completion POST requests, avoiding model loading/thrashing
        on local servers (LM Studio, llama.cpp, etc.) and saving token/inference latency.

        Returns a tuple ``(passed, was_connection_error)``:
          - ``(True, False)``   — server responded successfully (HTTP 2xx).
          - ``(False, False)``  — server responded with an HTTP error (401/403/404/5xx):
                                  the host IS reachable, just not this endpoint.
          - ``(False, True)``   — connection-level failure (WinError 10055, refused,
                                  timeout, generic requests.ConnectionError): the host is
                                  unreachable RIGHT NOW, so probing other models on the
                                  same base is wasted (per-host dedup in call_with_fallback).
        MUST NOT be called while holding self._lock (makes a network call).
        """
        api_base = endpoint_cfg.get('api_base') or endpoint_cfg.get('model_server', '')
        if not api_base:
            return (True, False)

        api_key = endpoint_cfg.get('api_key', 'EMPTY')
        headers = {'Authorization': f"Bearer {api_key}"} if api_key and api_key != 'EMPTY' else {}
        timeout = (1.5, SANITY_PROBE_TIMEOUT_SECONDS)

        try:
            session = _get_probe_session()
            base = api_base.rstrip('/')
            url = f"{base}/models"
            resp = session.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 404 and not base.endswith('/v1'):
                # Try with /v1/models if base didn't include /v1
                url_v1 = f"{base}/v1/models"
                resp = session.get(url_v1, headers=headers, timeout=timeout)

            if 200 <= resp.status_code < 300:
                return (True, False)
            elif resp.status_code in (401, 403):
                logger.warning(
                    f"[SanityProbe] Endpoint {api_base} rejected probe with auth error (HTTP {resp.status_code})")
                return (False, False)
            elif resp.status_code == 404:
                logger.warning(f"[SanityProbe] Endpoint {api_base} models endpoint not found (HTTP 404)")
                return (False, False)
            else:
                logger.warning(f"[SanityProbe] Endpoint {api_base} returned HTTP {resp.status_code}")
                return (False, False)
        except requests.exceptions.RequestException as e:
            # Connection-level failure: no HTTP response was received at all. The host is
            # unreachable right now (WinError 10055/10061, refused, timeout, DNS, ...), so
            # callers can dedup remaining same-base probes in this pass.
            # Record the transient-vs-hard class for the caller (same thread, read immediately):
            # a transient client-side blip must NOT write an endpoint cooldown. The 2-tuple
            # return is UNCHANGED — E2E fakes mock _sanity_probe as (passed, was_connection_error).
            _probe_err_class_local.value = _classify_probe_error(e)
            logger.warning(f"[SanityProbe] Probe connection failed for {api_base}: {e}")
            return (False, True)
        except Exception as e:
            logger.warning(f"[SanityProbe] Unexpected probe error for {api_base}: {e}")
            return (False, False)

    def pre_validate_endpoint_chain(self, chain: List[dict], instance_name: Optional[str] = None) -> List[dict]:
        """Filter the endpoint chain by running sanity probes on endpoints that need one.

        Chain-level form of the lazy per-endpoint probes in call_with_fallback's loop;
        run it only AFTER get_endpoint_chain returns (the lock is released there).

        Probe trigger model (per-connection health, NOT a global TTL): an endpoint is
        probed at most ONCE per fresh slot acquisition, and only when the caller has no
        LIVE connection to it. Gate, in priority order:
          - breaker open on this base            → keep, NO probe (busy machinery owns it)
          - instance holds a LIVE connection here → keep, NO probe (fast path — kills the flood)
          - blacklisted                          → drop, NO probe
          - else                                 → probe ONCE; pass → keep, fail → drop + cooldown

        ``instance_name``: if this instance already holds
        a live connection to an endpoint in the chain, that endpoint is fast-pathed — no
        re-probe across turns or engine retries of a still-live connection. This stops a
        healthy primary being probed every turn + every retry (the accept-queue flood).

        Thread-safety: self._lock is held ONLY for dict reads/writes (live-endpoint check,
        blacklist check, cooldown store, blacklist clear); it is RELEASED before
        _sanity_probe() makes its network call and RE-ACQUIRED after. Concurrent probes of
        the same endpoint are possible but benign (both test the same state within ms).

        Returns the filtered chain (may be shorter). If ALL endpoints fail validation,
        raises a clear RuntimeError — an empty chain would let call_with_fallback fall
        through to the generic "All API endpoints exhausted" error with no per-endpoint
        detail, hiding the real cause.
        """
        if not SANITY_PROBE_ENABLED or not chain:
            return chain

        now = time.time()
        validated = []

        for cfg in chain:
            cfg_base = cfg.get('api_base') or cfg.get('model_server', '')
            model = cfg.get('model', '')
            key = (normalize_api_base(cfg_base), model)

            # ── Breaker-aware skip: if the base's breaker is open (busy), keep
            # WITHOUT probing. A probe here would violate D1's "zero HTTP while busy" invariant
            # (its 503 carries the SERVER_BUSY_LOADING signature and would trip/re-grow the
            # breaker). The endpoint stays in the chain for the breaker machinery to handle
            # (single-probe recovery). ──
            if self._breaker_is_open(cfg_base):
                logger.debug(f"[APIRouter] Skipping sanity validation for '{model}' @ {cfg_base} "
                             f"(server breaker open — leaving to breaker/fallback machinery)")
                validated.append(cfg)
                continue

            # ── Committed-endpoint fast path: a real call already succeeded on THIS
            # endpoint for this instance (it is committed, see call_with_fallback) → skip the
            # probe entirely and keep it in the chain. The probe fires once per
            # connection-establishment — not because of any continuous health check — so the
            # next turn or engine retry must NOT re-probe an endpoint we already use. The
            # marker is cleared when the connection dies (timeout / success to a different
            # endpoint). ──
            # Read both the committed marker and the blacklist state in one locked pass so the
            # fast-path decision below is consistent (a marker pointing at a currently-blacklisted
            # endpoint must NOT fast-path). One lock, no I/O.
            if instance_name:
                with self._lock:
                    is_live = self._instance_committed_endpoint.get(instance_name) == key
                    blacklist = getattr(self, '_endpoint_blacklist', {})
                    blacklisted = key in blacklist and blacklist[key] > now
            else:
                with self._lock:
                    blacklist = getattr(self, '_endpoint_blacklist', {})
                    blacklisted = key in blacklist and blacklist[key] > now
                is_live = False

            # Shared-pool holder check (separate lock pass — _base_actively_held acquires
            # self._lock): True if ANY instance currently holds this endpoint. A base some
            # instance holds right now is demonstrably reachable, so a probe 'failure' under
            # load is a false negative — skip the probe. Self-limiting: if nobody holds it,
            # the dict won't contain the key → no skip → normal probe.
            shared_held = self._base_actively_held(key)

            # Fast path only when (committed OR shared-pool-held) AND not currently blacklisted.
            # A committed/shared endpoint that was just bad enough to be blacklisted (and whose
            # window has since expired) is no longer a trustworthy "live" connection — fall
            # through and probe it. The blacklist expiry timeout already bounds how long this
            # matters, and a genuinely dead endpoint is caught by the next real call's
            # connection timeout.
            if (is_live or shared_held) and not blacklisted:
                # logger.debug(f"[APIRouter] Skipping sanity probe for '{model}' @ {cfg_base} "
                #              f"(instance '{instance_name}' holds a live connection — fast path)")
                validated.append(cfg)
                continue

            # ── Blacklisted — drop without probing (blacklist takes precedence). ──
            if blacklisted:
                logger.debug(f"[APIRouter] Skipping endpoint '{model}' @ {cfg_base} "
                             f"(blacklisted — no sanity probe)")
                continue

            # ── Network probe (NO lock held — safe for I/O) — at most ONE per fresh acquisition. ──
            # No per-host dedup here: pre_validate_endpoint_chain has no production callers
            # (tests only), so the extra same-base probes it could fire never happen on the hot path.
            success, _ = self._sanity_probe(cfg)

            # Re-consult the breaker AFTER the probe: if the base tripped OPEN during the
            # probe (e.g. a busy 503 that carried the SERVER_BUSY_LOADING signature and was
            # recorded by _record_server_busy), keep the endpoint in the chain for the breaker
            # machinery to handle rather than dropping it — a cached/recorded "fail" would
            # remove it entirely, breaking failover.
            if success and self._breaker_is_open(cfg_base):
                logger.debug(f"[APIRouter] Keeping '{model}' @ {cfg_base} in chain "
                             f"(server breaker tripped open during probe — leaving to breaker machinery)")
                validated.append(cfg)
                continue

            if success:
                # Clear the blacklist entry on recovery (defensive — attribute may not
                # exist until the parallel B1 workstream lands).
                with self._lock:
                    blacklist = getattr(self, '_endpoint_blacklist', None)
                    if blacklist is not None and key in blacklist:
                        del blacklist[key]
                        failures = getattr(self, '_endpoint_deterministic_failures', None)
                        if failures is not None:
                            failures.pop(key, None)
                validated.append(cfg)
                logger.info(f"[APIRouter] Endpoint '{model}' @ {cfg_base} passed sanity probe.")
            else:
                # Probe failure = the endpoint is unreachable RIGHT NOW. Record it into the
                # cooldown so get_endpoint_chain filters it out on the next acquisition —
                # otherwise an engine retry of this same fresh acquisition would immediately
                # re-probe the just-failed endpoint (a probe is a real GET to llama.cpp).
                # This mirrors the real-call failure path at the end of call_with_fallback.
                if ENDPOINT_COOLDOWN_SECONDS > 0:
                    with self._lock:
                        self._cleanup_stale_failure_records(time.time())
                        self._endpoint_failure_times[key] = time.time()
                logger.info(f"[APIRouter] Endpoint '{model}' @ {cfg_base} "
                            f"failed sanity probe. Skipping (cooldown {ENDPOINT_COOLDOWN_SECONDS}s).")

        # If ALL endpoints failed validation, raise a clear error instead of returning
        # an empty chain (which would degrade to the generic exhaustion error in
        # call_with_fallback with no per-endpoint detail). The message carries the full
        # endpoint list so the failure is explicit and loggable.
        if not validated:
            details = '; '.join(f"{cfg.get('model', 'unknown')} @ {cfg.get('api_base') or cfg.get('model_server', '')}"
                                for cfg in chain)
            logger.error(f"[APIRouter] All endpoints failed sanity probe validation: {details}. "
                         f"Refusing to allocate — check endpoint configuration.")
            raise RuntimeError(f"All API endpoints failed pre-allocation sanity probe: {details}.")

        return validated

    def get_assigned_max_tokens(self, agent_type: str, instance_name: Optional[str] = None) -> Optional[int]:
        """Return the TRUE max_input_tokens of the endpoint actually about to be called
        (post-cursor-rotation chain head), or None if it can't be resolved. Read-only —
        does not advance any cursor."""
        try:
            chain = self.get_endpoint_chain(agent_type, instance_name=instance_name)
            if chain:
                limit = chain[0].get('max_input_tokens')
                if isinstance(limit, int) and limit > 0:
                    return limit
        except Exception:
            pass
        return None

    def get_endpoint_pricing(self, agent_type: str,
                             instance_name: Optional[str] = None) -> Optional[dict]:
        """Return the per-1M-token $ pricing of the endpoint about to be called.

        Pricing is per-endpoint, so it must be read from the endpoint OBJECT
        that the chain resolves to — never from the model-only telemetry
        fingerprint, which cannot distinguish two endpoints serving the same
        model at different rates. Mirrors get_assigned_max_tokens: resolves the
        chain head (post-instance-cursor-rotation) and matches it back to the
        endpoint by normalized (api_base, model). Read-only.

        Returns a pricing dict with the four ``*_per_m`` keys when the endpoint
        has any non-zero rate, or ``None`` when unpriced / unresolvable so the
        feature stays off (no cost reported).
        """
        try:
            chain = self.get_endpoint_chain(agent_type, instance_name=instance_name)
            if not chain:
                return None
            head = chain[0]
            head_base = normalize_api_base(head.get('api_base') or head.get('model_server', ''))
            head_model = head.get('model', '')
            with self._lock:
                # Match by routing key (api_base, model). Two enabled endpoints
                # sharing that key but differing pricing resolve to the first
                # (dict order) — the router itself cannot distinguish them.
                for ep in self.endpoints.values():
                    if (ep.enabled and normalize_api_base(ep.api_base) == head_base
                            and ep.model == head_model):
                        pricing = {
                            'input_per_m': ep.input_per_m,
                            'output_per_m': ep.output_per_m,
                            'cache_read_per_m': ep.cache_read_per_m,
                            'cache_write_per_m': ep.cache_write_per_m,
                        }
                        if is_priced(pricing):
                            return pricing
                        return None  # matched endpoint is unpriced
        except Exception:
            pass
        return None

    # ── Per-Instance Endpoint Cursor Management ───────────────────────────
    # Manages the "kick to next endpoint" mechanism. When inner-loop detection
    # happens, execution_engine calls advance_instance_endpoint() to move past
    # the failing endpoint before retrying. On success or dismissal, the cursor
    # is reset so the instance starts fresh from index 0 again.

    def advance_instance_endpoint(self, instance_name: str) -> int:
        """Advance endpoint cursor by one for the given instance (called on inner-loop detection)."""
        if not instance_name:
            return 0
        with self._lock:
            pos = self._instance_endpoint_position.get(instance_name, 0) + 1
            self._instance_endpoint_position[instance_name] = pos
            logger.debug(f"[APIRouter] Endpoint cursor advanced for '{instance_name}': "
                         f"position {pos - 1} → {pos}. Next call will skip past this endpoint.")
        return pos

    def reset_instance_endpoint(self, instance_name: str) -> None:
        """Reset endpoint cursor to zero for the given instance (called on success/dismissal)."""
        if not instance_name:
            return
        with self._lock:
            old_pos = self._instance_endpoint_position.pop(instance_name, None)
            if old_pos is not None and old_pos > 0:
                logger.debug(f"[APIRouter] Endpoint cursor reset for '{instance_name}': "
                             f"position {old_pos} → 0 (cleaned up).")

    def get_endpoint_pool_size(self, instance_name: str, agent_type: str = 'Compressor') -> int:
        """Number of DISTINCT rotating endpoints available to an instance's class.

        The rotating pool is the endpoint chain minus the Tier-4 general default,
        when the chain's last entry actually is that default (it is appended only
        when configured and not already represented in the chain), floored at 1
        (an agent with only the default still has one endpoint to use). Callers
        such as the compressor retry loop use this to know how many endpoints
        they may cycle through before the pool is exhausted — the compressor retries the
        SAME endpoint N times per round and only advances once a round is spent, so it needs
        the pool size up front to decide when to stop advancing.

        Read-only: it builds the chain but never mutates the cursor or endpoint state.
        ``get_endpoint_chain`` acquires ``self._lock`` internally for its whole body, so we
        deliberately do NOT re-acquire it here (that would self-deadlock). ``instance_name``
        is forwarded only so the rotation view is consistent with the instance's cursor; the
        returned count does not depend on the cursor. Any failure (chain build error, no
        endpoints) degrades to 1 — a single endpoint is always the safe answer.
        """
        try:
            chain, tier4_appended = self._build_endpoint_chain(agent_type, instance_name=None)
        except Exception as exc:
            logger.debug(f"[APIRouter] get_endpoint_pool_size for '{instance_name}': "
                         f"could not build chain for '{agent_type}' ({exc}); defaulting to 1.")
            return 1
        return max(1, len(chain) - (1 if tier4_appended else 0))

    @staticmethod
    def _is_context_exceeded_error(error: Exception) -> bool:
        """Check if an error indicates the input exceeded the model's context window.

        llama.cpp returns HTTP 400 with "exceed_context_size_error" in body.
        Other servers may use different patterns — catch them too.

        Checks both str(error) AND the structured .body dict (real openai SDK shape
        where str(err) is just the message but the decoded body carries the error type).
        """
        # Already a typed ContextWindowExceeded exception
        if isinstance(error, ContextWindowExceeded):
            return True

        err_str = str(error).lower()
        code = getattr(error, 'code', None)

        # Also check the structured body for context-exceeded patterns. The real openai
        # SDK (APIStatusError) stores the decoded JSON in .body but str(err) is just the
        # top-level message — so pattern matching on str alone misses the error type.
        body_str = ''
        for obj in (error, getattr(error, 'exception', None), getattr(error, '__cause__', None)):
            if obj is None:
                continue
            b = getattr(obj, 'body', None)
            if isinstance(b, dict):
                body_str = json.dumps(b).lower()
                break

        # Combine both sources for pattern matching
        combined = err_str + ' ' + body_str

        # llama.cpp and similar servers: HTTP 400 with context-size patterns
        if code == '400' and any(
                pattern in combined
                for pattern in ('exceed_context_size', 'context length', 'maximum input context', 'context window')):
            return True

        # Generic patterns from various servers.
        # Only trusted on HTTP 400: free-text phrases in a 5xx body (e.g. "max_tokens exceeded"
        # inside an upstream error payload) are NOT evidence of caller overflow — treating them as
        # context-exceeded would trigger fallback compression off a service failure.
        if code == '400' and any(pattern in combined
                                 for pattern in ('prompt is too long', 'input tokens exceed', 'max_tokens exceeded',
                                                 'exceeds the context limit')):
            return True

        return False

    # Quote-tolerant regexes for the string fallback of _extract_server_token_counts.
    # The \b after the closing quote guards against longer keys (e.g. 'n_ctx_train'):
    # ['"\] cannot match an underscore, so \bn_ctx\b never matches inside n_ctx_train.
    _RE_N_PROMPT_TOKENS = re.compile(r"['\"]\bn_prompt_tokens\b['\"]\s*:\s*(\d+)")
    _RE_N_CTX = re.compile(r"['\"]\bn_ctx\b['\"]\s*:\s*(\d+)")

    @classmethod
    def _extract_server_token_counts(cls, error: Exception) -> Tuple[Optional[int], Optional[int]]:
        """Return (n_prompt_tokens, n_ctx) from a context-exceeded error's HTTP body.

        Order:
          1. Structured: walk the .exception / __cause__ chain; if an openai APIError-style
             object exposes a dict .body, read body['error']['n_prompt_tokens'|'n_ctx']
             (tolerating flat bodies without the 'error' wrapper).
          2. Fallback: quote-tolerant regex over str(error) (word boundaries prevent
             'n_ctx' from matching longer keys like 'n_ctx_train').

        Returns (None, None) when neither field is recoverable. Never raises.
        """
        try:
            # 1. Structured read of the decoded HTTP body.
            candidates = []
            seen = set()
            for obj in (error, getattr(error, 'exception', None), getattr(error, '__cause__', None)):
                if obj is not None and id(obj) not in seen:
                    seen.add(id(obj))
                    candidates.append(obj)
            for obj in candidates:
                body = getattr(obj, 'body', None)
                if isinstance(body, dict):
                    inner = body.get('error')
                    if not isinstance(inner, dict):
                        inner = body  # tolerate flat bodies without the 'error' wrapper
                    n_prompt = inner.get('n_prompt_tokens')
                    n_ctx = inner.get('n_ctx')
                    n_prompt = int(n_prompt) if isinstance(n_prompt,
                                                           (int, float)) and not isinstance(n_prompt, bool) else None
                    n_ctx = int(n_ctx) if isinstance(n_ctx, (int, float)) and not isinstance(n_ctx, bool) else None
                    if n_prompt is not None or n_ctx is not None:
                        return (n_prompt, n_ctx)

            # 2. Regex fallback over the string form (dict-repr quoting varies between the
            # SDK message and raw-text servers; both single- and double-quoted keys match).
            err_str = str(error)
            m = cls._RE_N_PROMPT_TOKENS.search(err_str)
            n_prompt = int(m.group(1)) if m else None
            m = cls._RE_N_CTX.search(err_str)
            n_ctx = int(m.group(1)) if m else None
            return (n_prompt, n_ctx)
        except Exception:
            return (None, None)

    @staticmethod
    def _estimate_payload_tokens(messages, functions=None) -> Optional[int]:
        """Estimate total input tokens of a message list using the same estimator as the
        client-side pre-check in llm/base.py (get_message_stats per message).

        When ``functions`` (tool schemas) is provided, the serialized tools payload is
        counted too — the server tokenizes it as part of the prompt. Schema-counting
        failures are fail-soft (message-only total is still returned).

        Returns None when estimation fails — callers must treat that as "unknown" and must
        NOT make a context-exceeded decision off an unknown estimate.
        """
        if not messages:
            return 0
        try:
            from agent_cascade.utils.utils import estimate_functions_tokens, get_message_stats
            total = 0
            for m in messages:
                # Skip values that can leak via JSON parsing/logger recovery (mirrors base.py chat())
                if m is None or isinstance(m, (list, bool)):
                    continue
                total += get_message_stats(m)['tokens']
            try:
                total += estimate_functions_tokens(functions)
            except Exception as fn_err:
                logger.warning(f"[APIRouter] Tool-schema token estimation failed: {fn_err}")
            return total
        except Exception as est_err:
            logger.warning(f"[APIRouter] Payload token estimation failed: {est_err}")
            return None

    def _cleanup_stale_failure_records(self, now: float) -> None:
        """Remove failure records older than ENDPOINT_FAILURE_CLEANUP_HOURS to prevent unbounded growth.

        Caller must hold self._lock (all current call sites do).
        """
        if not self._endpoint_failure_times:
            return
        cutoff = now - (ENDPOINT_FAILURE_CLEANUP_HOURS * 3600)
        stale_keys = [key for key, ts in self._endpoint_failure_times.items() if ts < cutoff]
        if stale_keys:
            for key in stale_keys:
                del self._endpoint_failure_times[key]
            logger.debug(f"[APIRouter] Cleaned up {len(stale_keys)} stale endpoint failure record(s) "
                         f"(older than {ENDPOINT_FAILURE_CLEANUP_HOURS}h)")

        # Clean up stale deterministic failure counts — same staleness rule as the
        # cooldown records they accompany. And drop expired blacklist entries outright.
        stale_det = [
            k for k in self._endpoint_deterministic_failures
            if now - self._endpoint_failure_times.get(k, 0) > ENDPOINT_FAILURE_CLEANUP_HOURS * 3600
        ]
        for k in stale_det:
            del self._endpoint_deterministic_failures[k]

        expired_bl = [k for k, v in self._endpoint_blacklist.items() if now >= v]
        for k in expired_bl:
            del self._endpoint_blacklist[k]

    def _record_probe_cooldown(self, key: tuple, model: str, api_base: str, reason: str) -> None:
        """Record a probe-failed endpoint into the cooldown store (lock handled here).

        Centralizes the guard + lock + cleanup + dict write for the call_with_fallback
        probe-failure branches. (pre_validate_endpoint_chain inlines an equivalent guard
        rather than calling this helper.) ``reason`` is a short label for the debug log only
        — it does not affect behaviour.
        """
        if ENDPOINT_COOLDOWN_SECONDS > 0:
            with self._lock:
                self._cleanup_stale_failure_records(time.time())
                self._endpoint_failure_times[key] = time.time()
        logger.debug(f"[APIRouter] Endpoint '{model}' @ {api_base} "
                     f"failed sanity probe ({reason}). Skipping (cooldown {ENDPOINT_COOLDOWN_SECONDS}s).")

    # ── Per-Server Circuit Breaker ──────────────────────────

    def _is_server_busy_loading(self, error: Exception) -> bool:
        """True when an error means the BASE is busy, not just one model.

        A model-scoped failure short-circuits to False: ``Failed to load model '<id>'``
        is a refusal for THAT model (VRAM fit, bad args, missing backend). One
        autoloader base serves many models, so tripping the per-base breaker would
        blacklist the healthy ones; those errors only earn the per-(base, model)
        cooldown. Everything else keeps the previous contract: a 503 from the endpoint,
        or a base-level busy signature (connection cap, queue, explicit server-busy).
        Real per-model errors (404 model-not-found, 400 invalid-request) do not match
        either and therefore never trip the server breaker.
        """
        if is_model_scoped_failure(error):
            return False
        from agent_cascade.llm.base import ModelServiceError
        if isinstance(error, ModelServiceError) and str(getattr(error, 'code', None)) == '503':
            return True
        err_str = str(error).lower()
        return ('too many concurrent connections' in err_str
                or 'queue is unavailable' in err_str
                or 'server busy' in err_str
                or 'service unavailable' in err_str
                or 'failed to start' in err_str)

    def _busy_aware_delay(self, error: Exception, attempt: int) -> float:
        """Retry delay for a busy-loading error — long enough to span a real load.

        Starts from the generic backoff, then raises it to the
        ``SERVER_BUSY_RETRY_DELAY_SECONDS`` floor (0 disables the knob) and to any
        ``Retry-After`` the endpoint sent, so the per-endpoint retry budget covers a
        JIT model load instead of exhausting on sub-second retries. Bounded by
        ``LLM_CALL_DEADLINE_SECONDS`` (0 disables). The sleep is interruptible, so a
        large value is still safe to stop.
        """
        delay = calculate_backoff(attempt, self.policy)
        if SERVER_BUSY_RETRY_DELAY_SECONDS > 0:
            delay = max(delay, SERVER_BUSY_RETRY_DELAY_SECONDS)
        ra = _retry_after_seconds(error)
        if ra is not None:
            delay = max(delay, ra)
        if LLM_CALL_DEADLINE_SECONDS > 0:
            delay = min(delay, LLM_CALL_DEADLINE_SECONDS)
        return delay

    def _breaker_trip(self, base_key: str, reason: str) -> None:
        """Trip or re-trip (with grown window) the breaker for a normalized base.

        MUST be called under ``self._lock``.
        """
        now = time.monotonic()
        br = self._server_breakers.get(base_key)
        if br and br['state'] == 'open':
            return  # already open — keep original opened_at/window
        prev_window = br['window'] if br else BREAKER_BASE_WINDOW_SECONDS
        window = min(prev_window * BREAKER_WINDOW_GROWTH, BREAKER_MAX_WINDOW_SECONDS) \
            if br else BREAKER_BASE_WINDOW_SECONDS
        self._server_breakers[base_key] = {
            'state': 'open',
            'opened_at': now,
            'window': window,
            'probing': False,
        }
        logger.warning(f"[APIRouter] Server breaker OPEN for {base_key} "
                       f"(window={window:.0f}s): {reason}")

    def _record_server_busy(self, base_key: str, error: Exception) -> None:
        """Record a SERVER_BUSY_LOADING failure for a base (trip / grow breaker).

        No-op for errors that do not carry the busy-loading signature — real
        per-model errors (404/400) must never trip the server breaker.
        """
        if not self._is_server_busy_loading(error):
            return
        with self._lock:
            self._breaker_trip(base_key, f"{type(error).__name__}: {error}")

    def _breaker_should_skip(self, base: str) -> bool:
        """Consult-before-fire check for a raw api_base.

        Returns True when the caller must NOT fire an HTTP request at this base
        right now:
          - breaker 'open' and window not yet elapsed → skip;
          - breaker half-open and another caller holds the single probe slot → skip.

        As a side effect, when the open→half_open transition fires it claims THE single probe
        INLINE in this same critical section (sets ``probing``/``probe_owner``) so no other caller
        can also fire while we are the designated prober. Production then reads
        :meth:`_caller_holds_probe` and releases in a ``finally``; ``self._lock`` is non-reentrant,
        so we must NOT call :meth:`_breaker_claim_probe` here (it would self-deadlock).
        """
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.get(key)
            if not br:
                return False  # closed — proceed
            state = br['state']
            if state == 'open':
                if time.monotonic() - br['opened_at'] >= br['window']:
                    br['state'] = 'half_open'
                    # Claim THE single probe inline in this SAME critical section so no other caller can
                    # also fire while we are the designated prober. (self._lock is non-reentrant, so we
                    # cannot call _breaker_claim_probe here.) BOTH fields must be set: _caller_holds_probe
                    # (used by call_with_fallback's finally to release) checks probe_owner == get_ident().
                    br['probing'] = True
                    br['probe_owner'] = threading.get_ident()
                    logger.info(f"[APIRouter] Server breaker {key}: open → half_open "
                                f"(claiming exactly one probe)")
                    return False  # this caller won the single-probe claim — proceed
                return True  # still inside the open window
            # 'half_open': skip unless this caller wins the atomic probe claim.
            # NOTE: we are ALREADY holding self._lock (a non-reentrant Lock), so we must
            # NOT call _breaker_claim_probe here — it would re-acquire the same lock and
            # self-deadlock. Inline the compare-and-set instead (same semantics).
            if br.get('probing'):
                return True  # another caller holds THE single probe slot
            br['probing'] = True
            br['probe_owner'] = threading.get_ident()
            logger.info(f"[APIRouter] Server breaker {key}: half_open probe claimed "
                        f"(exactly one caller may fire HTTP)")
            return False  # this caller won the single-probe claim — proceed

    def _breaker_claim_probe(self, base: str) -> bool:
        """Atomically claim THE single half-open probe slot for a normalized base.

        Compare-and-set under ``self._lock``: only one caller can win; losers get
        False and must skip/fail fast. The winner fires its HTTP call WITHOUT the
        lock and MUST call :meth:`_breaker_release_probe` in a ``finally`` so a
        hung/terminated probe cannot wedge the breaker.
        """
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.get(key)
            if not br or br.get('probing'):
                return False
            br['probing'] = True
            br['probe_owner'] = threading.get_ident()
            return True

    def _caller_holds_probe(self, base: str) -> bool:
        """True when THIS thread holds the half-open probe claim for a base."""
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.get(key)
            return bool(br) and br.get('probing') and br.get('probe_owner') == threading.get_ident()

    def _breaker_release_probe(self, base: str) -> None:
        """Clear the probing flag (call in a finally after the half-open probe)."""
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.get(key)
            if br:
                br['probing'] = False

    def _breaker_on_success(self, base: str) -> None:
        """Probe/real-call success on this base → close the breaker."""
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.pop(key, None)
            if br:
                logger.info(f"[APIRouter] Server breaker {key}: → closed (call succeeded)")

    def _breaker_is_open(self, base: str) -> bool:
        """Non-mutating breaker-open check for BYPASS paths.

        Unlike :meth:`_breaker_should_skip` this NEVER transitions state or
        claims the probe slot — context-detection/captioning/image-gen callers
        must not consume the single half-open probe or delay the open→half_open
        transition. They only need "is this server currently off-limits?".
        """
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.get(key)
            if not br:
                return False
            if br['state'] == 'open':
                return time.monotonic() - br['opened_at'] < br['window']
            return True  # half_open/probing: probe slot reserved for real traffic

    def _breaker_wait_seconds_remaining(self, base: str) -> float:
        """Seconds left until the open breaker would allow a probe (0.0 if closed)."""
        key = normalize_api_base(base)
        with self._lock:
            br = self._server_breakers.get(key)
            if not br or br['state'] != 'open':
                return 0.0
            remaining = br['window'] - (time.monotonic() - br['opened_at'])
            return max(0.0, remaining)

    def _log_sanity_skip(self, endpoint_key, reason_key, msg_fmt, *args):
        """Emit a '[APIRouter] Skipping sanity probe' DEBUG line only the FIRST time this
        (endpoint, reason) pair is seen in the process. The reason string is part of the dict
        key, so a change of reason for the same endpoint naturally re-logs. Collapses the
        per-acquisition sanity-skip chatter (BUG_0291 item 4); the event stays recoverable —
        only its repetition is suppressed."""
        key = (endpoint_key, reason_key)
        if key in self._sanity_probe_logged:
            return
        with self._lock:
            if key in self._sanity_probe_logged:
                return
            self._sanity_probe_logged[key] = True
        logger.debug(msg_fmt, *args)

    # ── Retry + Fallback Execution ───────────────────────────────────────

    def call_with_fallback(self,
                           agent_type: str,
                           call_fn: Callable,
                           *args,
                           allocated_tokens: Optional[int] = None,
                           messages: Optional[list] = None,
                           functions: Optional[list] = None,
                           preferred_endpoint_id: Optional[str] = None,
                           **kwargs) -> Any:
        """
        Execute ``call_fn(*args, **kwargs)`` with automatic endpoint fallback.
        Supports both regular functions and generators.

        Concurrency is controlled at the agent lifecycle level via SlotPool.
        For conc=0 endpoints: the instance's lifecycle slot is synced via
        sync_sticky_slot() at call entry and held for the whole turn (sticky — no
        per-call release). For conc>0/-1 endpoints: no shared-pool interaction.

        Args:
            agent_type: The type of agent making the call (e.g., 'coder', 'researcher')
            call_fn: The function to execute with the selected endpoint config
            allocated_tokens: Optional - the agent's allocated context size in tokens.
                           Retained for API compatibility; it does NOT inflate any cfg's
                           max_input_tokens (see get_endpoint_chain Tier-1 note).
            messages: Optional - the caller's message list. Enables the context-exceeded gate
                      (A1/A2) to estimate payload size against the endpoint's configured
                      max_input_tokens. When absent, a server-side context-exceeded error is
                      treated as a service error (never triggers fallback compression).
            functions: Optional - the caller's active tool schemas. Counted by the A1/A2
                       gate's payload estimator alongside messages (the server tokenizes the
                       tools array as part of the prompt). When absent, only messages are
                       estimated. Never forwarded to call_fn.
            *args, **kwargs: Additional arguments passed to call_fn. If ``agent_instance_name``
                          is present it is forwarded as ``instance_name`` to rotate the chain.
        """
        # Extract instance name from kwargs (set by execution_engine) so we can
        # apply per-instance cursor rotation and skip already-failed endpoints.
        _inst_name = kwargs.pop('agent_instance_name', None)

        # G1: honour a pool-level Stop (or per-instance termination) at call entry, before
        # any chain resolution, D1 fail-fast wait, or lazy sanity probe fires. Lock-free predicate
        # (no _pool_lock, no inst.is_terminated) — see helpers._should_abort_lockfree.
        if _should_abort_lockfree(self._pool, _inst_name):
            logger.debug(f"[TERMINATION] Aborting call_with_fallback for '{_inst_name}' before chain resolution (stop requested or instance terminated)")
            raise AgentTerminatedError(_inst_name or 'unknown')

        # ── Bounded fail-fast wait when every remaining endpoint sits on a
        # breaker-open physical server. Zero HTTP to busy bases; wait is capped by
        # SERVER_BUSY_WAIT_CAP_SECONDS so this can never hot-loop. After the cap the call
        # degrades with ServerBusyError (a plain RuntimeError subclass) — NOT
        # FallbackCompressionRequired — so the context-compression path stays untouched.
        #
        # NOTE: the wait is a PRE-LOOP step (run once before the endpoint loop), NOT a
        # wrapper around the loop. Wrapping the loop in `for _busy_cycle in range(2)` made
        # the exhaustion `raise RuntimeError` below unreachable on the normal path (cycle 0
        # implicit-continued to cycle 1, swallowing the raise). Running the wait once up
        # front keeps the endpoint loop a single pass that hits its natural exhaustion raise.
        chain = self.get_endpoint_chain(
            agent_type,
            allocated_tokens=allocated_tokens,
            instance_name=_inst_name,
        )

        # BUG_0503: optional advisory preferred endpoint — prepend the chosen endpoint's
        # cfg to the resolved chain (deduped) so breaker/fallback semantics stay intact.
        # Unknown id → log and continue with the resolved chain unchanged (fail-safe).
        # BUG_0743: suppress the prepend when a failover advance has happened for this
        # instance (cursor > 0) — re-pinning the head would defeat the cursor rotation
        # just applied by get_endpoint_chain, so the rotated chain heads the retry.
        # Tier preference resumes next turn (cursor resets at turn end). No instance /
        # cursor 0 → prepend as before; no preferred id → block never entered.
        if preferred_endpoint_id:
            _cursor = 0
            if _inst_name:
                with self._lock:
                    _cursor = self._instance_endpoint_position.get(_inst_name, 0)
            if _cursor > 0:
                logger.info(f"[APIRouter] {agent_type}: preferred endpoint '{preferred_endpoint_id}' "
                            f"prepend suppressed (instance '{_inst_name}' cursor={_cursor}); "
                            f"rotated chain heads failover retry")
            else:
                _pe_cfg = self.get_preferred_endpoint_cfg(preferred_endpoint_id)
                if _pe_cfg is not None:
                    _pe_identity = self._cfg_identity(_pe_cfg)
                    chain = [_pe_cfg] + [
                        c for c in chain
                        if self._cfg_identity(c) != _pe_identity
                    ]
                    _pe_base = _pe_cfg.get('api_base') or _pe_cfg.get('model_server', '')
                    logger.info(f"[APIRouter] {agent_type}: preferred endpoint '{preferred_endpoint_id}' "
                                f"prepended to chain ({_pe_cfg.get('model')} @ {_pe_base})")
                elif self.get_endpoint(preferred_endpoint_id) is not None:
                    logger.warning(f"[APIRouter] {agent_type}: preferred endpoint "
                                   f"'{preferred_endpoint_id}' not eligible "
                                   f"(disabled/blacklisted/cooling); using resolved chain unchanged")
                else:
                    logger.warning(f"[APIRouter] {agent_type}: preferred_endpoint_id "
                                   f"'{preferred_endpoint_id}' not found; using resolved chain unchanged")

        # FIX (Tier-4 visibility): the "only the global default will be used" log is emitted
        # in THREE places so it covers BOTH ways the effective chain ends up Tier-4-only:
        #   1. len(chain) == 1 right here — the agent had NO effective Tier-1/Tier-3 endpoints
        #      at all (the "mystery" hardcoded default, e.g. whatever_is_on @ localhost:1234).
        #   2. Inside the endpoint loop's probe-failure branch — Tier-1 endpoints EXISTED but
        #      every one failed its lazy sanity probe, so only the Tier-4 default remains.
        #   3. The per-host dedup-skip branch (same base already connection-failed this pass)
        #      — identical block, same guard; kept in sync with case 2 by inspection.
        # _tier4_only_logged guards against double-logging when BOTH conditions could apply in a
        # single call attempt (e.g. a single-Tier-1 endpoint that fails its probe). A Tier-4
        # entry inside a multi-endpoint chain is normal last-resort fallback and is never logged.
        _tier4_only_logged = False

        if len(chain) == 1 and self._matches_global_default(chain[0]):
            _t4_cfg = chain[0]
            _t4_model = _t4_cfg.get('model', 'unknown')
            _t4_base = _t4_cfg.get('api_base') or _t4_cfg.get('model_server', 'unknown')
            logger.info(f"[APIRouter] {agent_type}: no effective endpoints, using global default "
                        f"'{_t4_model}' @ {_t4_base}")
            _tier4_only_logged = True

        # ── Sanity probe is LAZY — each endpoint is probed at most once, just before
        # it is tried (gate at the top of the loop below). Fixes WinError 10055 socket-buffer
        # exhaustion: the former eager pre_validate_endpoint_chain call here probed every
        # fallback on EVERY turn even when a committed healthy primary was never going to
        # fall back. Lazy probing means a live primary costs ZERO probe HTTP to its fallbacks.
        # (Per-endpoint gate priority order is documented in the loop below.) ──
        # D1 fail-fast scan uses the NON-mutating _breaker_is_open (not _breaker_should_skip):
        # a pre-loop claim of the single half-open probe would wedge recovery — the endpoint
        # loop re-consults, sees half_open/probing, skips the busy base, and the claimed probe
        # never fires. Only the endpoint loop's consult may claim it.
        if chain and all(
                self._breaker_is_open(cfg.get('api_base') or cfg.get('model_server', 'unknown')) for cfg in chain):
            remaining = max(
                self._breaker_wait_seconds_remaining(cfg.get('api_base') or cfg.get('model_server', 'unknown'))
                for cfg in chain)
            wait = min(remaining, SERVER_BUSY_WAIT_CAP_SECONDS)
            if wait > 0:
                logger.warning(f"[APIRouter] All endpoints for '{agent_type}' are on breaker-open servers. "
                               f"Failing fast: waiting {wait:.1f}s (cap {SERVER_BUSY_WAIT_CAP_SECONDS:.0f}s) "
                               f"before retrying — zero HTTP requests while busy.")
                try:
                    # Termination-aware sleep (D1 requirement).
                    _interruptible_sleep(wait, self._pool, _inst_name)
                except AgentTerminatedError:
                    raise

        all_errors = []

        # Per-host dedup within this pass: bases that failed with a CONNECTION-level error
        # (host unreachable right now — WinError 10055/10061, refused, timeout). Remaining
        # same-base endpoints skip their probes (record cooldown + continue, no HTTP) so we
        # don't fire N sequential probes at a host whose socket buffers are already exhausted.
        _probe_failed_bases: set = set()

        for cfg_idx, llm_cfg in enumerate(chain):
            # G2: stop the cascade from advancing to the next endpoint after a Stop (and
            # prevent a post-stop FIFO re-acquire). Runs before the lazy-probe gate, the
            # breaker consult and sync_sticky_slot. Lock-free predicate — see helpers.
            if _should_abort_lockfree(self._pool, _inst_name):
                logger.debug(f"[TERMINATION] Aborting endpoint cascade for '{_inst_name}' at '{llm_cfg.get('model', 'unknown')}'")
                raise AgentTerminatedError(_inst_name or 'unknown')

            # ── Lazy sanity probe: validate THIS endpoint only, just before trying it.
            # Same gate as pre_validate_endpoint_chain but for the current endpoint alone — a
            # live committed primary costs ZERO probe HTTP to its fallbacks (WinError 10055).
            # Gates in priority order: breaker-open → skip (breaker machinery owns it);
            # committed-live + not blacklisted → fast-path, no probe; blacklisted → skip;
            # else probe once — pass proceeds, fail records a cooldown and moves on.
            # (Cooldown-filtered endpoints never reach here — get_endpoint_chain drops them.) ──
            if SANITY_PROBE_ENABLED and agent_type:
                _probe_base = llm_cfg.get('api_base') or llm_cfg.get('model_server', '')
                _probe_key = (normalize_api_base(_probe_base), llm_cfg.get('model', ''))
                _now_probe = time.time()

                # ── Per-host dedup (see _probe_failed_bases above): same base already
                # connection-failed this pass → skip the probe (no HTTP), record cooldown,
                # move on. Mirrors the probe-failure branch below except it does not fire a
                # request that would also fail. ──
                if normalize_api_base(_probe_base) in _probe_failed_bases:
                    logger.debug(f"[APIRouter] Skipping probe for '{llm_cfg.get('model', '')}' @ {_probe_base} "
                                 f"(same base already failed with connection error this pass)")
                    if ENDPOINT_COOLDOWN_SECONDS > 0:
                        with self._lock:
                            self._cleanup_stale_failure_records(time.time())
                            self._endpoint_failure_times[_probe_key] = time.time()
                    # Tier-4 visibility (mirrors probe-failure branch): if the ONLY
                    # remaining entry is the actual global default, log that fact.
                    _t4 = self._tier4_default_after(chain, cfg_idx)
                    if not _tier4_only_logged and _t4 is not None:
                        logger.info(f"[APIRouter] {agent_type}: no effective endpoints "
                                    f"(all filtered/exhausted), using global default "
                                    f"'{_t4.get('model', 'unknown')}' @ "
                                    f"{_t4.get('api_base') or _t4.get('model_server', 'unknown')}")
                        _tier4_only_logged = True
                    continue

                if self._breaker_is_open(_probe_base):
                    self._log_sanity_skip(
                        (_probe_base, llm_cfg.get('model', '')), 'breaker-open',
                        "[APIRouter] Skipping sanity probe for '%s' @ %s (server breaker open — leaving to breaker/fallback machinery)",
                        llm_cfg.get('model', ''), _probe_base)
                else:
                    if _inst_name:
                        with self._lock:
                            _is_live = self._instance_committed_endpoint.get(_inst_name) == _probe_key
                            _blacklist = getattr(self, '_endpoint_blacklist', {})
                            _blacklisted = _probe_key in _blacklist and _blacklist[_probe_key] > _now_probe
                    else:
                        with self._lock:
                            _blacklist = getattr(self, '_endpoint_blacklist', {})
                            _blacklisted = _probe_key in _blacklist and _blacklist[_probe_key] > _now_probe
                        _is_live = False

                    # Shared-pool holder check (separate lock pass — _base_actively_held acquires
                    # self._lock): True if ANY instance currently holds this endpoint. A base some
                    # instance holds right now is demonstrably reachable, so a probe 'failure'
                    # under load (e.g. a busy local server mid-stream on another agent's request)
                    # is a false negative — skip the probe instead of cooldown+demote.
                    # Self-limiting: if nobody holds it, the dict won't contain the key → no skip.
                    _shared_held = self._base_actively_held(_probe_key)

                    if _is_live and not _blacklisted:
                        self._log_sanity_skip(
                            (_probe_base, llm_cfg.get('model', '')), 'live-connection',
                            "[APIRouter] Skipping sanity probe for '%s' @ %s (instance '%s' holds a live connection — fast path)",
                            llm_cfg.get('model', ''), _probe_base, _inst_name)
                    elif _shared_held and not _blacklisted:
                        self._log_sanity_skip(
                            (_probe_base, llm_cfg.get('model', '')), 'shared-pool-holder',
                            "[APIRouter] Skipping sanity probe for '%s' @ %s (shared-pool holder active — base demonstrably reachable)",
                            llm_cfg.get('model', ''), _probe_base)
                    elif _blacklisted:
                        logger.debug(f"[APIRouter] Skipping endpoint '{llm_cfg.get('model', '')}' @ {_probe_base} "
                                     f"(blacklisted — no sanity probe)")
                        continue
                    else:
                        # Network probe (NO lock held — safe for I/O) — at most ONE per fresh
                        # acquisition of this endpoint.
                        _probe_ok, _probe_conn_err = self._sanity_probe(llm_cfg)

                        # Re-consult the breaker AFTER the probe: if the base tripped OPEN during
                        # the probe (e.g. a busy 503 carrying the SERVER_BUSY_LOADING signature),
                        # do NOT drop it — leave it to the breaker machinery below (the consult
                        # will skip or claim the single probe). Mirrors pre_validate_endpoint_chain.
                        if _probe_ok and self._breaker_is_open(_probe_base):
                            logger.debug(f"[APIRouter] Keeping '{llm_cfg.get('model', '')}' @ {_probe_base} "
                                         f"(server breaker tripped open during probe — leaving to breaker machinery)")
                        elif _probe_ok:
                            # Clear the blacklist entry on recovery (defensive — attribute
                            # may not exist until the parallel B1 workstream lands).
                            with self._lock:
                                _blacklist = getattr(self, '_endpoint_blacklist', None)
                                if _blacklist is not None and _probe_key in _blacklist:
                                    del _blacklist[_probe_key]
                                    _failures = getattr(self, '_endpoint_deterministic_failures', None)
                                    if _failures is not None:
                                        _failures.pop(_probe_key, None)
                            logger.debug(f"[APIRouter] Endpoint '{llm_cfg.get('model', '')}' @ {_probe_base} "
                                         f"passed sanity probe.")
                        else:
                            # Probe failure — two distinct causes, handled differently:
                            #   * CONNECTION-level (_probe_conn_err=True): the host was unreachable
                            #     RIGHT NOW. Whether to penalize depends on WHY (see
                            #     _classify_probe_error): a transient client-side blip (e.g. WinError
                            #     10055 / WSAENOBUFS) means the host is actually healthy — writing a
                            #     cooldown would lock out a good endpoint for ENDPOINT_COOLDOWN_SECONDS
                            #     and silently demote the agent to the global default. A hard failure
                            #     (refused, DNS, ...) keeps today's behaviour: record the cooldown so
                            #     get_endpoint_chain filters it out on the next acquisition (otherwise
                            #     an engine retry of this same fresh acquisition would immediately
                            #     re-probe the just-failed endpoint). The classification is read from
                            #     the thread-local set by _sanity_probe in THIS synchronous call.
                            #   * HTTP-level (_probe_conn_err=False, 401/403/404/5xx): the host IS
                            #     reachable — only this endpoint is bad. Keep today's behaviour exactly:
                            #     write the cooldown. Do NOT consult the thread-local here (it may hold a
                            #     STALE value from an earlier connection-error probe in this same thread).
                            if _probe_conn_err:
                                _err_class = getattr(_probe_err_class_local, 'value', None)  # 'transient' | 'hard' | None
                                if _err_class == 'transient':
                                    logger.warning(
                                        f"[APIRouter] Endpoint '{llm_cfg.get('model', '')}' @ {_probe_base} "
                                        f"failed sanity probe with a TRANSIENT client-side socket error — "
                                        f"NOT penalizing endpoint (no cooldown). Will re-probe on next acquisition.")
                                else:
                                    # 'hard' or None (defensive default): EXACTLY today's behaviour.
                                    self._record_probe_cooldown(_probe_key, llm_cfg.get('model', ''), _probe_base, 'unreachable')
                            else:
                                # HTTP-level failure (401/403/404/5xx): host reachable, endpoint bad.
                                # EXACTLY today's behaviour — write the cooldown; do NOT touch the thread-local.
                                self._record_probe_cooldown(_probe_key, llm_cfg.get('model', ''), _probe_base, 'HTTP error')

                            # Connection-level failure → the host is unreachable RIGHT NOW. Mark
                            # the base so remaining same-base endpoints skip their probes this
                            # pass (per-host dedup). HTTP-level failures (401/403/404/5xx) do NOT
                            # mark the base — the host IS reachable, only this endpoint is bad.
                            if _probe_conn_err:
                                _probe_failed_bases.add(normalize_api_base(_probe_base))

                            # Tier-4 visibility (case 2): this was a NON-default endpoint that
                            # just failed its probe. Log "using global default" ONLY when the
                            # ONLY remaining entry is the actual Tier-4 default (identity
                            # check, not a positional assumption). The early len(chain)==1
                            # check cannot see this (probing is lazy, inside the loop). Guarded
                            # by _tier4_only_logged so a single call attempt logs at most once.
                            _t4 = self._tier4_default_after(chain, cfg_idx)
                            if not _tier4_only_logged and _t4 is not None:
                                logger.info(f"[APIRouter] {agent_type}: no effective endpoints "
                                            f"(all filtered/exhausted), using global default "
                                            f"'{_t4.get('model', 'unknown')}' @ "
                                            f"{_t4.get('api_base') or _t4.get('model_server', 'unknown')}")
                                # Observability: the INFO above reads as routine and
                                # masked the WinError-10055 incident, where a HEALTHY configured
                                # model was silently demoted to the default. When this substitution
                                # is caused by probe/cooldown filtering of a NON-default endpoint,
                                # name BOTH models at WARNING so it cannot be missed again.
                                logger.warning(
                                    f"[APIRouter] {agent_type}: demoting from configured model "
                                    f"'{llm_cfg.get('model', '')}' @ {_probe_base} (probe/cooldown filtered) "
                                    f"to global default '{_t4.get('model', '')}'. Security-relevant agents run on a different model.")
                                _tier4_only_logged = True

                            continue

            # Default per-endpoint retry count from policy. Endpoint config (max_retries field)
            # overrides this — explicit endpoint max_retries always takes precedence.
            max_retries = self.policy.endpoint_max_retries

            concurrency_limit = 0
            rate_limit_rpm = 0  # Default: unlimited
            rate_limit_tpm = 0  # Default: unlimited

            # Resolve endpoint-specific settings — always try to read from
            # the endpoint config, even for the default fallback endpoint.
            # The default endpoint may also be in self.endpoints with its own
            # concurrency setting (Phase 1 fix).
            # Match on (normalized_base, model): with many endpoints sharing one
            # physical server, a raw-base first-match could return the wrong
            # endpoint's settings.
            endpoint_base = llm_cfg.get('api_base') or llm_cfg.get('model_server', 'unknown')
            _norm_endpoint_base = normalize_api_base(endpoint_base)
            with self._lock:
                for ep in self.endpoints.values():
                    if (ep.enabled and normalize_api_base(ep.api_base) == _norm_endpoint_base
                            and ep.model == llm_cfg.get('model')):
                        max_retries = ep.max_retries
                        concurrency_limit = ep.concurrency_limit
                        rate_limit_rpm = ep.rate_limit_rpm
                        rate_limit_tpm = getattr(ep, 'rate_limit_tpm', 0)
                        break

            def execute_api_call():
                """Execute the API call. The agent already holds its endpoint's lifecycle slot for this turn."""
                result = call_fn(llm_cfg, *args, **kwargs)
                if not isinstance(result, (list, dict, str)) and hasattr(result, '__iter__'):
                    # Generator — pull first chunk to detect API errors early
                    it = iter(result)
                    try:
                        first_chunk = next(it)
                    except StopIteration:
                        # Empty generator — close to release any underlying resources.
                        try:
                            result.close()
                        except Exception:
                            pass
                        return iter([])

                    def _gen_wrapper(first, rest):
                        yield first
                        try:
                            yield from rest
                        finally:
                            # Sticky slot: the permit lives on the instance and is released
                            # only at lifecycle points (sleep/exit/handoff/reuse/stop/dismiss) —
                            # NOT when the stream completes (R9). No per-call release here.
                            # Close the underlying generator to release HTTP connection
                            try:
                                rest.close()
                            except Exception:
                                pass

                    return _gen_wrapper(first_chunk, it)

                return result

            endpoint_name = llm_cfg.get('model', 'unknown')

            # ── Consult-before-fire: never fire HTTP at a busy physical server.
            # Applies to EVERY tier including the Tier-4 default. Endpoints sharing
            # this normalized base all skip together; different-server failover is unaffected.
            if self._breaker_should_skip(endpoint_base):
                logger.info(f"[APIRouter] Server busy — skipping endpoint '{endpoint_name}' @ {endpoint_base} "
                            f"(breaker open / another agent probing)")
                continue

            # ── Sticky slot (replaces the former per-call acquisition). ──
            # Sync the agent's lifecycle slot with THIS endpoint, the only place where
            # "which endpoint am I actually calling now" is known:
            #   - conc=0 endpoint → acquire (or sticky-keep) the shared sequential slot
            #     BEFORE any HTTP fires. No ungated conc=0 path exists: acquire blocks at
            #     FIFO tail by design. The permit is NOT released per call — it stays held
            #     across turns on this endpoint (that is what stops model trashing).
            #   - conc>0/-1 endpoint → drop the shared slot now if held (fallback-back
            #     drop, requirement 2); hold nothing extra.
            # Releases happen only at lifecycle points (sleep/exit/handoff/reuse/stop/dismiss).
            if _inst_name and self._pool and (cfg_idx == 0 or concurrency_limit == 0):
                try:
                    self.sync_sticky_slot(
                        self._pool.get_instance(_inst_name),
                        origin='sticky',
                        target_cfg=llm_cfg,
                        concurrency_limit=concurrency_limit,
                    )
                except AgentTerminatedError:
                    raise
                except Exception as e:
                    # Sticky sync failure must NOT be swallowed: continuing would leave a
                    # conc=0 attempt ungated (no valid slotless state exists).
                    # Log loudly, then re-raise so the caller's exception handling deals with
                    # it / moves to the next endpoint rather than firing an ungated HTTP call.
                    logger.error(
                        f"[APIRouter] Sticky slot sync failed for '{_inst_name}' "
                        f"(endpoint={endpoint_name} @ {endpoint_base}): {e}",
                        exc_info=True,
                    )
                    raise

            # Half-open probe custody: when THIS thread won the single-probe claim it must be
            # released on EVERY exit path from the attempt loop (success/exception/exhaustion).
            _holds_probe = self._caller_holds_probe(endpoint_base)
            try:
                for attempt in range(max_retries + 1):
                    # Cancellation between attempts: user Stop (pool-level) OR this instance in
                    # terminated_instances — the same membership test as before, plus the stop read,
                    # via the lock-free predicate (no _pool_lock, no inst.is_terminated).
                    if _should_abort_lockfree(self._pool, _inst_name):
                        logger.debug(f"[TERMINATION] Aborting LLM call for '{_inst_name}' (stop requested or instance terminated)")
                        raise AgentTerminatedError(_inst_name or 'unknown')

                    try:
                        # Rate limiting: enforce per-endpoint/fleet limits before each call attempt.
                        # Each retry attempt counts against the rate limit.
                        if settings.FLEET_RATE_LIMIT_ENABLED:
                            _single_agent = (concurrency_limit in (0, 1))
                            _est_tokens = 0
                            if rate_limit_tpm > 0:
                                _est_tokens = self._estimate_payload_tokens(messages, functions=functions) or 0
                            try:
                                self._fleet_limiter.acquire_slot(
                                    endpoint_base,
                                    rate_limit_rpm=rate_limit_rpm,
                                    rate_limit_tpm=rate_limit_tpm,
                                    est_tokens=_est_tokens,
                                    pool=self._pool,
                                    instance_name=_inst_name,
                                    single_agent=_single_agent,
                                    endpoint_name=endpoint_name,
                                )
                            except FleetRateLimitWaitExceeded as wait_exc:
                                wait_err = (f"Endpoint '{endpoint_name}' @ {endpoint_base} "
                                            f"skipped: {wait_exc}")
                                logger.warning(f"[APIRouter] {wait_err}")
                                all_errors.append(wait_err)
                                break
                        elif rate_limit_rpm > 0:
                            with self._lock:
                                if endpoint_base not in self._endpoint_call_history:
                                    self._endpoint_call_history[endpoint_base] = collections.deque()
                            # Loop until we successfully record this call (handles race conditions when multiple threads sleep)
                            while True:
                                now = time.time()
                                wait_time = 0.0
                                with self._lock:
                                    history = self._endpoint_call_history[endpoint_base]
                                    # Sliding window: remove calls older than RATE_LIMIT_WINDOW_SECONDS
                                    while history and now - history[0] >= RATE_LIMIT_WINDOW_SECONDS:
                                        history.popleft()
                                    # Check if we're over the limit — calculate wait time instead of raising
                                    if len(history) >= rate_limit_rpm:
                                        wait_time = RATE_LIMIT_WINDOW_SECONDS - (now - history[0])
                                # Sleep outside the lock to avoid blocking other threads
                                if wait_time > 0:
                                    logger.debug(
                                        f"[APIRouter] Rate limit reached for '{endpoint_name}' @ {endpoint_base}. "
                                        f"Waiting {wait_time:.1f}s before next call ({rate_limit_rpm} rpm)")
                                    # Interruptible sleep: check termination every 0.5s during rate-limit wait
                                    _interruptible_sleep(wait_time, self._pool, _inst_name)
                                # After sleeping, re-check and try to record (loop handles contention)
                                with self._lock:
                                    now = time.time()
                                    history = self._endpoint_call_history[endpoint_base]
                                    while history and now - history[0] >= RATE_LIMIT_WINDOW_SECONDS:
                                        history.popleft()
                                    if len(history) < rate_limit_rpm:
                                        # Track this call atomically within the same lock to prevent race conditions
                                        history.append(now)
                                        break  # Successfully recorded, exit loop

                        # Check termination/stop again just before making the actual API call,
                        # in case a Stop arrived or the instance was terminated during the rate-limit
                        # wait or backoff. Same lock-free predicate as G3 (no _pool_lock, no inst.is_terminated).
                        if _should_abort_lockfree(self._pool, _inst_name):
                            logger.debug(
                                f"[TERMINATION] Aborting before API call for '{_inst_name}' (stop requested or instance terminated)")
                            raise AgentTerminatedError(_inst_name or 'unknown')

                        result = execute_api_call()

                        # Success on this base → close any open/half-open breaker.
                        self._breaker_on_success(endpoint_base)

                        # Track the last successful endpoint config for automatic recovery.
                        # Stored only after complete success (including all retries), not during retries.
                        # This enables Tier 3 (last-successful) fallback when agent-specific endpoints become unavailable.
                        with self._lock:
                            self._last_successful_endpoint_cfg = copy.deepcopy(llm_cfg)

                        # Clear deterministic failure count and blacklist on success.
                        _det_key = (normalize_api_base(endpoint_base), endpoint_name)
                        with self._lock:
                            self._endpoint_deterministic_failures.pop(_det_key, None)
                            if _det_key in self._endpoint_blacklist:
                                del self._endpoint_blacklist[_det_key]
                                logger.info(f"[APIRouter] Endpoint '{endpoint_name}' @ {endpoint_base} "
                                            f"recovered — blacklist cleared.")

                        # Record the committed endpoint for this instance (last
                        # successful call). A real call just succeeded on it, so a live
                        # connection is established. This is what lets the committed-live fast
                        # path in call_with_fallback's lazy probe gate (and pre_validate_endpoint_chain)
                        # skip the probe on the next turn / engine retry of this same endpoint.
                        # When we succeed on a DIFFERENT endpoint than previously committed, the
                        # old connection is no longer in use — the new key simply replaces it.
                        if _inst_name:
                            _fo_warning = None
                            with self._lock:
                                self._instance_committed_endpoint[_inst_name] = _det_key
                                # Also update the GLOBAL last-active marker so any unassigned
                                # agent (e.g. a child spawned via call_agent) picks up the
                                # endpoint this call just succeeded on. Store the endpoint ID
                                # for O(1) Tier 1.5 lookup — immune to name/model changes.
                                _la_id = self._endpoint_id_for_key(_det_key[0], _det_key[1])
                                self._last_active_endpoint = _la_id
                                # BUG_0532: keep _last_released_endpoint in sync with active.
                                # It is otherwise written ONLY on slot release (slot_queue.py),
                                # so it freezes while no slot-holder releases (conc=-1 agents
                                # never hold one; sticky slots live for the holder's whole run).
                                # A frozen released marker then BEATS the fresher active marker
                                # at Tier 1.5 (`released or active` in get_endpoint_chain) →
                                # opt-in agents inherit a stale/foreign endpoint. Invariant after
                                # this write: released == active, so released is never staler.
                                # Unconditional mirror (incl. None): if the endpoint no longer
                                # maps to an enabled endpoint both markers clear → Tier 1.5
                                # degrades to Tier-4 via the existing graceful path.
                                # _endpoint_id_for_key is lock-required and does NOT re-acquire
                                # (same with self._lock scope above). No new log line: session
                                # -restore tests count `last_released_endpoint →` DEBUG per release.
                                self._last_released_endpoint = _la_id

                                # BUG_0664: endpoint-failover observability. Record ONLY when this
                                # successful call landed off the chain head (cfg_idx != 0) — i.e. the
                                # call actually fell back from its assigned/intended endpoint. Written
                                # to GIL-atomic simple fields on the AgentInstance (see agent_instance.py);
                                # system_info's "Endpoint Health" block surfaces them. A notice is also
                                # queued onto the canonical _tool_warnings queue after self._lock is
                                # released (see below) so the agent sees the transition without polling.
                                # Guarded so it never runs on the happy head path, and wrapped so a
                                # bookkeeping bug can never break a call whose result is already going
                                # to return.
                                if cfg_idx != 0 and self._pool is not None:
                                    try:
                                        _fo_inst = self._pool.get_instance(_inst_name)
                                        if _fo_inst is not None:
                                            _from_cfg = chain[0]
                                            _from_ep = (
                                                f"{_from_cfg.get('model', 'unknown')}@"
                                                f"{_from_cfg.get('api_base') or _from_cfg.get('model_server', 'unknown')}")
                                            _to_ep = f"{endpoint_name}@{endpoint_base}"
                                            _fo_reason = (all_errors[-1][:200]
                                                          if all_errors else 'no error recorded')
                                            _fo_ts = time.strftime('%Y-%m-%d %H:%M', time.localtime())
                                            _fo_count = (
                                                getattr(_fo_inst, '_endpoint_failover_count', 0) + 1)
                                            _fo_transition = (
                                                f"{_from_ep} -> {_to_ep} : {_fo_reason} @ {_fo_ts}")
                                            _fo_inst._endpoint_failover_count = _fo_count
                                            _fo_inst._last_endpoint_failover = _fo_transition
                                            _fo_warning = (
                                                f"{ENDPOINT_FAILOVER_WARNING_PREFIX} "
                                                f"{ENDPOINT_FAILOVER_FAILED_LABEL} {_from_ep} -> "
                                                f"{ENDPOINT_FAILOVER_ACTIVE_LABEL} {_to_ep} : "
                                                f"{_fo_reason} @ {_fo_ts} "
                                                f"(failovers this run: {_fo_count}); "
                                                f"{ENDPOINT_FAILOVER_HEALTH_HINT}")
                                    except Exception as _fo_exc:  # noqa: BLE001 — never fail a succeeded call
                                        logger.debug(
                                            f"[APIRouter] failover record skipped for '{_inst_name}': {_fo_exc}")
                            # Queue AFTER releasing self._lock: _queue_tool_warning acquires
                            # inst._compression_lock, so nesting it under the router lock would
                            # add a router._lock -> _compression_lock edge (deadlock risk).
                            if _fo_warning:
                                try:
                                    from agent_cascade.operation_manager.path_security import _queue_tool_warning
                                    _queue_tool_warning(self._pool, _inst_name, _fo_warning)
                                except Exception as _fo_exc:  # noqa: BLE001 — never fail a succeeded call
                                    logger.debug(
                                        f"[APIRouter] failover notification skipped for '{_inst_name}': {_fo_exc}")

                        # Sticky slot: no per-call release on success (generator or not) —
                        # the permit lives on the instance and is released only at lifecycle
                        # points (sleep/exit/handoff/reuse/stop/dismiss).
                        return result

                    except Exception as e:
                        if settings.FLEET_RATE_LIMIT_ENABLED:
                            self._fleet_limiter.clear_thread_reservation()

                        # AgentTerminatedError is a clean abort signal — re-raise immediately
                        # without logging, retrying, or moving to next endpoint.
                        if isinstance(e, AgentTerminatedError):
                            raise

                        err_msg = str(e)

                        # ── Deterministic failure counting ──
                        # If this error is a deterministic client error (it will recur on every
                        # attempt to this endpoint), increment the consecutive-failure counter.
                        # Reaching ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD blacklists the
                        # endpoint for ENDPOINT_BLACKLIST_SECONDS — it won't be re-allocated by
                        # get_endpoint_chain until then. Non-deterministic failures (network,
                        # timeout, 5xx) reset the counter: they may be transient.
                        _det_key = (normalize_api_base(endpoint_base), endpoint_name)
                        if is_deterministic_client_error(e):
                            with self._lock:
                                count = self._endpoint_deterministic_failures.get(_det_key, 0) + 1
                                self._endpoint_deterministic_failures[_det_key] = count
                                if count >= ENDPOINT_DETERMINISTIC_FAILURE_THRESHOLD:
                                    # Blacklist this endpoint for a long window.
                                    self._endpoint_blacklist[_det_key] = time.time() + ENDPOINT_BLACKLIST_SECONDS
                                    logger.warning(
                                        f"[APIRouter] Endpoint '{endpoint_name}' @ {endpoint_base} "
                                        f"BLACKLISTED for {ENDPOINT_BLACKLIST_SECONDS}s after "
                                        f"{count} consecutive deterministic failures. Last error: {err_msg[:200]}")
                        else:
                            # Non-deterministic failure — reset the counter (transient issue).
                            with self._lock:
                                if _det_key in self._endpoint_deterministic_failures:
                                    del self._endpoint_deterministic_failures[_det_key]

                            # Timeout → slot release: a non-deterministic failure is a
                            # connection-level event — the classic case is a CONNECTION TIMEOUT,
                            # which means this endpoint's live connection has DIED. Release the
                            # instance's committed-endpoint marker so the NEXT acquisition
                            # re-probes from the top instead of fast-pathing a dead connection.
                            # This is what makes the per-slot health model correct (user
                            # invariant). A deterministic failure (bad request shape) does NOT
                            # reach this branch — that endpoint is still reachable, so its
                            # committed-endpoint marker is left intact.
                            if _inst_name:
                                with self._lock:
                                    if self._instance_committed_endpoint.get(_inst_name) == _det_key:
                                        del self._instance_committed_endpoint[_inst_name]

                        # SERVER_BUSY_LOADING signature → trip/grow the per-server breaker.
                        # Real per-model errors (404/400) do NOT match and never
                        # trip it — they only earn the per-(base,model) cooldown on exhaustion.
                        if self._is_server_busy_loading(e):
                            self._record_server_busy(endpoint_base, e)
                            # BUG_0210: the endpoint card's retry count is authoritative even when
                            # the server reports busy/loading. This caller keeps retrying the SAME
                            # endpoint up to `max_retries` (with normal exponential backoff) before
                            # failing over. Cross-caller protection is unchanged: the breaker above
                            # makes every OTHER caller skip this base (consult-before-fire), and the
                            # single-probe holder still owns recovery. Previously a busy 503 broke
                            # out to failover as soon as the next chain entry was on a different
                            # base, silently capping the card's retry count at 1 regardless of what
                            # the user configured (autoloader model-load/queue 503s hit this path).
                            logger.debug(
                                f"[APIRouter] Server busy on '{endpoint_name}' @ {endpoint_base} "
                                f"(attempt {attempt+1}/{max_retries+1}) — honoring endpoint retry budget")

                        # Detect context window exceeded errors and advance cursor.
                        # Unlike CharacterRunDetected/MaxTokenExceeded (which occur during streaming
                        # in execution_engine), context-exceeded happens here at API call time.
                        # Advance the per-instance cursor so engine-level retries skip past this endpoint.
                        # _inst_name was extracted from kwargs at call entry (kwargs.pop removed it).
                        if _inst_name and self._is_context_exceeded_error(e):
                            # ── A1/A2 gate: sanity-check a server-side context-exceeded error against the
                            # endpoint's CONFIGURED limit before triggering fallback compression.
                            # A 400 under model-swap/eviction conditions (server now running a smaller
                            # window than configured) is NOT evidence of caller overflow — compressing
                            # the caller's history off it was the 2026-08-21 incident (see
                            # reports/fallback-compression-misclass-and-stop-cascade.md).
                            #   - payload <= every verified bound → service error: do NOT advance the
                            #     cursor, do NOT compress — fall through to generic retry/cascade handling.
                            #   - payload >  any verified bound → genuine overflow (existing behavior).
                            #   - unknown limit (<=0) and no server-reported n_ctx → never interpret as
                            #     context-exceeded; treat as service error and fall through.
                            #     DEFAULT_MAX_INPUT_TOKENS is NEVER used as a stand-in here (mirrors the
                            #     `max_input_tokens > 0` gate in llm/base.py's client-side context pre-check).
                            _cfg_limit = llm_cfg.get('max_input_tokens') or 0
                            _has_known_limit = isinstance(_cfg_limit, int) and _cfg_limit > 0
                            # TYPED ContextWindowExceeded (no HTTP status code) is raised by the client-side
                            # pre-check in llm/base.py, which already compared against the real limit — trust it
                            # unconditionally (preserves pre-gate behavior for genuine client-detected overflow).
                            # SERVER errors (status-carrying ModelServiceError etc.) are only trusted when the
                            # payload provably exceeds a VERIFIED bound: the server-reported n_prompt_tokens
                            # vs the configured limit and/or ~0.95 × the server-reported n_ctx. Only when the
                            # server reports no counts does the local estimator decide (vs configured limit).
                            _genuine_overflow = isinstance(e, ContextWindowExceeded)
                            if not _genuine_overflow:
                                srv_n_prompt, srv_n_ctx = self._extract_server_token_counts(e)
                                _bounds = []
                                if _has_known_limit:
                                    _bounds.append(_cfg_limit)
                                if isinstance(srv_n_ctx, int) and srv_n_ctx > 0:
                                    _bounds.append(int(srv_n_ctx * _SERVER_CTX_SAFETY_FACTOR))
                                if isinstance(srv_n_prompt, int) and srv_n_prompt > 0 and _bounds:
                                    # Server-reported counts are AUTHORITATIVE — the estimator never runs.
                                    _genuine_overflow = any(srv_n_prompt > b for b in _bounds)
                                    if _genuine_overflow:
                                        logger.warning(
                                            f"[APIRouter] Context-exceeded for '{_inst_name}' on endpoint "
                                            f"'{endpoint_name}': server-reported n_prompt_tokens={srv_n_prompt} exceeds "
                                            f"verified bound(s) {dict(zip(('configured_limit', 'safety_fraction_of_n_ctx'), _bounds))} "
                                            f"(n_ctx={srv_n_ctx}) — genuine overflow.")
                                # srv_n_prompt present but NO verified bound (unknown limit and no n_ctx):
                                # preserve the 2026-08-21 invariant — never interpret as context-exceeded;
                                # fall through to estimation, which also requires a known limit.
                            if not _genuine_overflow and _has_known_limit:
                                _estimated = self._estimate_payload_tokens(messages, functions=functions)
                                _genuine_overflow = _estimated is not None and _estimated > _cfg_limit
                            if not _genuine_overflow:
                                # Service error (state drift / unknown limit / estimation failure):
                                # fall through to generic retry-within-endpoint then cascade below.
                                # The cursor is deliberately NOT advanced — that mechanism is reserved
                                # for genuine context errors (reset happens at turn end anyway).
                                if not _has_known_limit:
                                    logger.warning(
                                        f"[APIRouter] Context-exceeded reported by server for '{_inst_name}' "
                                        f"on endpoint '{endpoint_name}' but the endpoint has no configured "
                                        f"max_input_tokens — treating as service error, falling through to next endpoint."
                                    )
                                elif isinstance(srv_n_prompt, int) and srv_n_prompt > 0:
                                    logger.warning(
                                        f"[APIRouter] Context-exceeded reported by server for '{_inst_name}' "
                                        f"on endpoint '{endpoint_name}': server-reported n_prompt_tokens={srv_n_prompt} "
                                        f"(n_ctx={srv_n_ctx}) fits every verified bound — treating as service error, "
                                        f"falling through to next endpoint.")
                                elif _estimated is None:
                                    logger.warning(
                                        f"[APIRouter] Context-exceeded reported by server for '{_inst_name}' "
                                        f"on endpoint '{endpoint_name}' but payload token estimation failed — "
                                        f"treating as service error, falling through to next endpoint.")
                                else:
                                    logger.warning(
                                        f"[APIRouter] Context-exceeded reported by server for '{_inst_name}' "
                                        f"on endpoint '{endpoint_name}' but payload fits configured limit "
                                        f"{_cfg_limit} (~{_estimated} tokens) — treating as service error, "
                                        f"falling through to next endpoint.")
                            if _genuine_overflow:
                                # For Compressor agents: just advance cursor (they handle their own compression)
                                if agent_type.lower().startswith('compressor'):
                                    new_pos = self.advance_instance_endpoint(_inst_name)
                                    logger.warning(f"[APIRouter] Context window exceeded for Compressor '{_inst_name}' "
                                                   f"on endpoint '{endpoint_name}'. Cursor advanced to {new_pos}.")
                                else:
                                    # Advance cursor NOW so retry uses a different (hopefully larger) endpoint after compression.
                                    new_pos = self.advance_instance_endpoint(_inst_name)
                                    logger.warning(
                                        f"[APIRouter] Context window exceeded for '{_inst_name}' "
                                        f"on endpoint '{endpoint_name}'. Triggering iterative fallback compression. "
                                        f"Cursor advanced to {new_pos}.")
                                    # Lazy import to avoid potential circular imports
                                    from agent_cascade.exceptions import FallbackCompressionRequired
                                    raise FallbackCompressionRequired(_inst_name,
                                                                      agent_type,
                                                                      endpoint_name,
                                                                      original_error=e) from e

                        # NOTE: CharacterRunDetected/MaxTokenExceeded exceptions are raised during
                        # generator iteration inside execution_engine.py, after this method has returned.
                        # All endpoint advancement for those errors happens via
                        # _handle_inner_loop_detection → advance_instance_endpoint.
                        # This block only handles connection/timeout/etc. errors from execute_api_call.

                        # All errors (connection, timeout, etc.) retry within the current
                        # endpoint first, then cascade through the fallback chain on exhaustion.
                        # Compact one-line summary at WARNING; full traceback demoted to DEBUG
                        # and deduped per (endpoint, root-cause) so a high-rate outage does not
                        # dump 20-60 lines of stack on every attempt.
                        summary = format_endpoint_error(e)
                        error_msg = (f"Endpoint '{endpoint_name}' @ {endpoint_base} "
                                     f"attempt {attempt+1}/{max_retries+1}: {summary}")
                        logger.warning(f"[APIRouter] {error_msg}")
                        all_errors.append(error_msg)

                        # Full traceback at DEBUG, deduped per endpoint+root-cause (once per window).
                        if TB_DEDUP.should_log_full_tb(TB_DEDUP.get_tb_key(e)):
                            logger.debug(f"[APIRouter] {error_msg}\nTraceback:\n{traceback.format_exc()}")

                        _fleet_delay = 0.0
                        if settings.FLEET_RATE_LIMIT_ENABLED and is_rate_limited(e):
                            _fleet_delay = self._fleet_limiter.notify_rate_limited(
                                endpoint_base,
                                e,
                                attempt=attempt,
                                single_agent=(concurrency_limit in (0, 1)),
                            )

                        if attempt < max_retries:
                            # Busy-loading 503s wait long enough to span a real model load
                            # (honour Retry-After when present); HTTP 429 uses the shared fleet
                            # cooldown when enabled (honouring Retry-After); everything else
                            # keeps the centralized backoff policy.
                            if self._is_server_busy_loading(e):
                                delay = self._busy_aware_delay(e, attempt + 1)
                            elif _fleet_delay > 0.0:
                                delay = _fleet_delay
                            elif settings.FLEET_RATE_LIMIT_ENABLED and is_rate_limited(e):
                                ra = _retry_after_seconds(e)
                                delay = max(calculate_backoff(attempt + 1, self.policy), ra or 0.0)
                            else:
                                delay = calculate_backoff(attempt + 1, self.policy)
                            logger.info(f"[APIRouter] Backing off {delay:.1f}s before retry "
                                        f"for endpoint '{endpoint_name}' @ {endpoint_base}")
                            # Interruptible sleep: check termination every 0.5s during retry backoff
                            _interruptible_sleep(delay, self._pool, _inst_name)
            finally:
                # Sticky slot: no per-endpoint release — the permit (if any) lives on the
                # instance and is released only at lifecycle points. On chain exhaustion
                # the next call re-syncs against the fresh chain (drop or re-acquire).
                if _holds_probe:
                    self._breaker_release_probe(endpoint_base)

            logger.info(f"[APIRouter] Exhausted retries for endpoint '{endpoint_name}'. Moving to next...")

            # Record failure time for cooldown tracking when abandoning this endpoint after all retries.
            # Rate limit waits are self-imposed throttles, not real failures — only record on actual exhaustion.
            # Keyed per-(normalized base, model) so shared-base endpoints stay independent (Change C).
            if ENDPOINT_COOLDOWN_SECONDS > 0:
                now = time.time()
                with self._lock:
                    # Clean up stale records to prevent unbounded growth
                    self._cleanup_stale_failure_records(now)
                    self._endpoint_failure_times[(normalize_api_base(endpoint_base), endpoint_name)] = now
                logger.debug(f"[APIRouter] Endpoint '{endpoint_name}' @ {endpoint_base} marked as failed. "
                             f"Cooldown for {ENDPOINT_COOLDOWN_SECONDS}s.")

        # ── Final degradation for busy servers: if the chain is exhausted and every endpoint
        # was on a breaker-open physical server, this is "server busy — will retry", NOT an
        # unrecoverable failure. Raise a distinguishable ServerBusyError (a plain
        # RuntimeError subclass) so callers can degrade cleanly; it is deliberately NOT a
        # FallbackCompressionRequired, so the context-compression path stays untouched.
        if chain and all(
                self._breaker_is_open(cfg.get('api_base') or cfg.get('model_server', 'unknown')) for cfg in chain):
            logger.error(f"[APIRouter] Server busy — will retry: all endpoints for '{agent_type}' are on "
                         f"breaker-open servers (wait cap {SERVER_BUSY_WAIT_CAP_SECONDS:.0f}s already used). "
                         f"No HTTP requests were sent to the busy server.")
            raise ServerBusyError(f"Server busy — will retry: all endpoints for agent type '{agent_type}' are on a "
                                  f"busy physical server (circuit breaker open, wait cap exhausted).")

        # Attach the compact per-endpoint list as structured data so llm_call can
        # build a readable terminal message WITHOUT parsing str(e). First line of the message is
        # kept EXACTLY ("All API endpoints exhausted ...") — existing tests assert on that prefix.
        exc = RuntimeError(f"All API endpoints exhausted for agent type '{agent_type}'.\n" + '\n'.join(all_errors))
        exc.endpoint_failures = all_errors  # List[str], one compact line per endpoint/attempt
        raise exc

    # ── Media Auto-Captioning ──────────────────────────────────────────────
    # When image/audio/video items lack a caption and the active endpoint lacks that
    # modality's capability, generate a caption via the caption endpoint
    # (agent_priorities['caption']). Prompts + placeholders + capability maps are the
    # module-scope _CAPTION_PROMPTS / _CAPTION_PLACEHOLDERS / _CAPTION_CAPABILITY /
    # _CAPTION_ABSENT_DEFAULT constants (single source of truth).

    @staticmethod
    def _has_uncaptioned_media(messages, modalities=('image',)):
        """Check if any message contains a *modalities* item without a caption.

        modalities is a set/list of ContentItem field names ('image'/'audio'/'video').
        """
        modalities = set(modalities)
        for msg in messages:
            if isinstance(msg.content, list):
                for item in msg.content:
                    for m in modalities:
                        val = item.get(m) if isinstance(item, dict) else getattr(item, m, None)
                        if val:
                            cap = item.get('caption') if isinstance(item, dict) else getattr(item, 'caption', None)
                            if not cap:
                                return True
        return False

    @staticmethod
    def _has_uncaptioned_images(messages):
        """Check if any message contains images without captions."""
        return APIRouter._has_uncaptioned_media(messages, ('image',))

    @staticmethod
    def _normalized_caption_mode(pool) -> str:
        """Return a normalized image caption mode ('auto'/'always'/'off') from pool settings.

        Defensive read: invalid/unknown values fall back to 'auto' (the default).
        """
        try:
            mode = getattr(getattr(pool, 'settings', None), 'image_caption_mode', 'auto')
        except Exception:
            return 'auto'
        if mode in ('auto', 'always', 'off'):
            return mode
        return 'auto'

    # ── BUG_0554: caption-before-restore handoff ──────────────────────────────
    # media_gen asks caption_restore_deferral_warranted() at tool-call time whether the
    # router's caption pass will ACTUALLY caption the media it is about to produce. When
    # yes, media_gen registers its pending restore via register_deferred_vram_restore()
    # instead of reloading the model, and caption_media() fires it after captioning — so
    # the caption model runs while VRAM is free and only ONE model reloads afterwards.

    def _active_endpoint_handles_modality(self, instance_name: Optional[str],
                                          agent_type: str, modality: str) -> bool:
        """True when the instance's active endpoint natively handles *modality* (auto-skip).

        Single source of the modality→checker mapping shared by caption_media()'s auto-mode
        gate and caption_restore_deferral_warranted(). Unknown modality → False (caption).
        """
        checker = {
            'image': self._is_active_endpoint_vision,
            'audio': self._is_active_endpoint_audio,
            'video': self._is_active_endpoint_video,
        }.get(modality)
        if checker is None:
            return False
        return bool(checker(instance_name, agent_type=agent_type))

    def caption_restore_deferral_warranted(self, instance_name: Optional[str], modality: str,
                                           agent_type: str = 'generalist') -> bool:
        """True when the caption pass will actually caption *modality* (BUG_0554 warrant).

        Mirrors caption_media()'s trigger decision — mode gate, auto-mode native skip, and
        caption-endpoint resolution — so media_gen defers its VRAM restore ONLY when the
        caption model would genuinely load (a placeholder-only path loads no model and must
        NOT defer; restore stays immediate). Returns False (conservative: restore now) when
        the inputs are absent or unresolvable.
        """
        if not instance_name or modality not in _CAPTION_CAPABILITY:
            return False
        mode = self._normalized_caption_mode(self._pool)
        if mode == 'off':
            return False
        if mode == 'auto' and self._active_endpoint_handles_modality(instance_name, agent_type, modality):
            return False
        cfg = self._get_caption_endpoint_cfg(agent_type, instance_name=instance_name, modality=modality) \
            or self._get_media_endpoint_for_agent(agent_type, instance_name=instance_name, modality=modality)
        return cfg is not None

    def register_deferred_vram_restore(self, instance_name: str, restore_fn: Callable[[], None]) -> None:
        """Mailbox write: media_gen hands a pending VRAM restore to the caption pass."""
        with self._lock:
            if self._deferred_vram_restores.get(instance_name) is not None:
                # Cross-turn drop: the previous deferral was never fired (its media item left
                # llm_messages before the caption pass ran). Harmless — the next-turn
                # _restore_turn_state net already restores via the pending _state_label.
                logger.debug(f"[APIRouter] Overwriting stale deferred VRAM restore for "
                             f"'{instance_name}' (cross-turn drop; _restore_turn_state self-heals)")
            self._deferred_vram_restores[instance_name] = restore_fn

    def clear_deferred_vram_restore(self, instance_name: str) -> None:
        """Mailbox clear (BUG_0555): drop a pending VRAM restore for *instance_name*.

        The next-turn ``_restore_turn_state`` fallback path calls this after it has already
        restored via the pending ``_state_label`` + held slot, so a stale deferred entry
        cannot later fire a redundant multi-GB state/load from a ``caption_media`` call.
        Idempotent: a no-op when no entry is pending. Deliberately does NOT re-gate the
        deferred closure on ``_state_label`` (that would reintroduce BUG_0554 finding 3 — the
        held-endpoint route must stay label-independent).
        """
        if not instance_name:
            return
        with self._lock:
            if self._deferred_vram_restores.pop(instance_name, None) is not None:
                logger.debug(f"[APIRouter] Cleared stale deferred VRAM restore for "
                             f"'{instance_name}' (next-turn fallback restore consumed it)")

    def _fire_deferred_vram_restore(self, instance_name: Optional[str]) -> None:
        """Run and clear any restore media_gen deferred for *instance_name* (BUG_0554).

        Called from caption_media()'s finally on EVERY exit path — after captioning (the
        happy path), on skip paths (mode off / native / nothing to caption) and on exception
        — so a deferred restore is never stranded. A callback failure is logged and swallowed:
        the restore itself is best-effort (autoloader JIT cold-reload self-heals) and must
        never break the caption pass or the turn that follows it.
        """
        if not instance_name:
            return
        with self._lock:
            restore_fn = self._deferred_vram_restores.pop(instance_name, None)
        if restore_fn is None:
            return
        logger.info(f"[APIRouter] Firing deferred media_gen VRAM restore for '{instance_name}' "
                    f"(caption pass complete)")
        try:
            restore_fn()
        except Exception as e:
            logger.warning(f"[APIRouter] Deferred VRAM restore failed for '{instance_name}': {e}",
                           exc_info=True)

    def _matches_global_default(self, cfg: dict) -> bool:
        """True when *cfg* resolves to the Tier-4 global default (same normalized base+model).

        The per-instance ``_last_endpoint_config`` records only ``api_base``/``model``, so a
        call served by the global default cannot be matched against ``self.endpoints``. This
        helper lets capability decisions (notably ``vision_enabled``) attribute that call to
        ``default_llm_cfg`` instead of treating it as unknown/text-only.
        """
        if not isinstance(cfg, dict):
            return False
        defaults = self.default_llm_cfg or {}
        if not defaults:
            return False
        cfg_base = normalize_api_base(cfg.get('api_base') or cfg.get('model_server', ''))
        def_base = normalize_api_base(defaults.get('api_base') or defaults.get('model_server', ''))
        return cfg_base == def_base and cfg.get('model', '') == defaults.get('model', '')

    def _tier4_default_after(self, chain: List[dict], cfg_idx: int) -> Optional[dict]:
        """Return the global-default cfg when it is the only remaining chain entry.

        Used by the probe-failure / per-host-dedup visibility logs: the "only the
        global default remains" message may fire only when the remaining entry is
        the ACTUAL Tier-4 default (identity check, not a positional assumption).
        """
        remaining = chain[cfg_idx + 1:]
        if len(remaining) == 1 and self._matches_global_default(remaining[0]):
            return remaining[0]
        return None

    def _is_active_endpoint_capable(self,
                                    instance_name: Optional[str],
                                    agent_type: str = '',
                                    capability: str = 'vision_enabled',
                                    absent_default: bool = True) -> bool:
        """Return True if the instance's CURRENTLY-allocated endpoint declares *capability*.

        Generalizes the former ``_is_active_endpoint_vision`` to any modality. Resolves
        the instance's ``_last_endpoint_config``, matches api_base + model against the
        live registry, and returns that endpoint's capability flag.

        When the instance has NO endpoint config yet (fresh create / session restore /
        reset), resolves the FIRST endpoint its next call will try via ``get_endpoint_chain``
        (using the caller-supplied ``agent_type`` — the same class ``call_with_fallback``
        uses) and reads that head cfg's capability.

        Conservative (returns False -> caption) when ``instance_name``/pool are absent,
        there is no resolvable endpoint chain, or a recorded endpoint matches neither a
        live enabled endpoint nor the explicitly configured global default.

        Absent-flag asymmetry (Risk R3 — the #1 silent bug): the matched-registry
        ``getattr(ep, capability, False)`` default is pinned False for EVERY modality
        because an ``APIEndpoint`` always carries the field, so the default is dead there
        and must not be flipped. Only the two DICT-READ fallbacks — the Tier-4 global
        default and the chain head — use *absent_default*: vision absent == capable
        (True, legacy seed default, matching ``_get_any_media_endpoint``), but
        audio/video absent == NOT capable (False), since those dataclass flags default
        False. Copying vision's True default for audio/video would silently disable
        audio/video captioning for every non-omni endpoint.
        """
        if not instance_name or self._pool is None:
            return False
        inst = self._pool.get_instance(instance_name)
        cur_cfg = getattr(inst, '_last_endpoint_config', None) if inst is not None else None
        if isinstance(cur_cfg, dict):
            cur_base = normalize_api_base(cur_cfg.get('api_base') or cur_cfg.get('model_server', ''))
            cur_model = cur_cfg.get('model', '')
            with self._lock:
                for ep in self.endpoints.values():
                    if not ep.enabled:
                        continue
                    if normalize_api_base(ep.api_base) == cur_base and ep.model == cur_model:
                        # Typed APIEndpoint always carries the field; default is dead -> False.
                        return bool(getattr(ep, capability, False))
            # No matching registered endpoint -> served by the Tier-4 global default.
            # Honour its capability flag from General Settings; absent -> absent_default.
            if self._matches_global_default(cur_cfg):
                defaults = self.default_llm_cfg or {}
                return bool(defaults.get(capability, absent_default))
            return False

        # ── No endpoint allocated yet (session restore / fresh instance) ──────
        # The next call_with_fallback() starts at the head of this instance's chain, so
        # that is the effective "active" endpoint for the caption decision. A registered
        # endpoint's cfg always carries the capability (to_llm_cfg); a bare Tier-4 default
        # cfg may omit it -> read absent_default. An empty/unresolvable chain still falls
        # back to captioning. Use the caller's agent_type (same as caption_media /
        # _get_media_endpoint_for_agent) so chain resolution matches the caption choice.
        if not agent_type:
            agent_type = getattr(inst, 'agent_class', '') or 'generalist'
        try:
            chain = self.get_endpoint_chain(agent_type, instance_name=instance_name)
        except ValueError as e:
            logger.debug(f"[APIRouter] Capability check ({capability}): no endpoint chain for "
                         f"'{instance_name}': {e}")
            return False
        if not chain:
            return False
        return bool(chain[0].get(capability, absent_default))

    def _is_active_endpoint_vision(self, instance_name: Optional[str], agent_type: str = '') -> bool:
        """True if the active endpoint is vision-capable (absent flag == capable, legacy)."""
        return self._is_active_endpoint_capable(instance_name, agent_type, 'vision_enabled', True)

    def _is_active_endpoint_audio(self, instance_name: Optional[str], agent_type: str = '') -> bool:
        """True if the active endpoint accepts audio (absent flag == NOT capable -> caption)."""
        return self._is_active_endpoint_capable(instance_name, agent_type, 'audio_enabled', False)

    def _is_active_endpoint_video(self, instance_name: Optional[str], agent_type: str = '') -> bool:
        """True if the active endpoint accepts video (absent flag == NOT capable -> caption)."""
        return self._is_active_endpoint_capable(instance_name, agent_type, 'video_enabled', False)

    def _get_any_media_endpoint(self, modality: str = 'image') -> Optional[dict]:
        """Return the config of any enabled endpoint capable of *modality*.

        Generalizes ``_get_any_vision_endpoint``. The capability flag + its absent-flag
        default come from the modality maps (Risk R3): image absent == capable (legacy),
        audio/video absent == NOT capable. The global default is only a valid caption
        endpoint when it is not explicitly marked as lacking *modality*; returning it
        otherwise would route media to an endpoint that cannot read it.
        """
        req = _CAPTION_CAPABILITY[modality]
        absent = _CAPTION_ABSENT_DEFAULT[modality]
        with self._lock:
            for ep in self.endpoints.values():
                if ep.enabled and getattr(ep, req, absent):
                    return ep.to_llm_cfg()
            # Fallback: default config (absent flag == this modality's absent_default).
            if self.default_llm_cfg and self.default_llm_cfg.get(req, absent):
                cfg = copy.deepcopy(self.default_llm_cfg)
                cfg.setdefault(req, absent)
                return cfg
        return None

    def _get_caption_endpoint_cfg(self,
                                  agent_type: str,
                                  instance_name: Optional[str] = None,
                                  modality: str = 'image') -> Optional[dict]:
        """Return a caption endpoint config from ``agent_priorities['caption']`` for *modality*.

        Mirrors ``_get_media_endpoint_for_agent``'s role at the captioning
        endpoint-selection step, but resolves the reserved pseudo-key
        ``agent_priorities['caption']`` (an ordered ``List[endpoint_id]``, exactly
        like the ``skill_selector`` pseudo-key) instead of the agent chain.

        A caption list is a direct fallback list, NOT a rotated agent chain, so it
        is iterated in order and the FIRST entry that resolves to an enabled,
        capability-adequate endpoint for *modality* wins. Stale/removed ids and entries
        with an empty ``api_base`` are dropped, mirroring the empty-api_base drop in
        ``skills.selector.resolve_endpoints`` and the id-validation in
        ``set_agent_priorities``. The capability predicate uses
        ``_CAPTION_CAPABILITY``/``_CAPTION_ABSENT_DEFAULT`` so a vision-only endpoint is
        NOT chosen for audio/video (Risk R3: an absent ``audio_enabled`` means NOT
        capable). A breaker-open head is deliberately NOT skipped here -- the existing
        per-item breaker gate in ``caption_media`` degrades it to the modality
        placeholder like any other caption failure.

        Returns that endpoint's ``to_llm_cfg()``, or ``None`` when the caption list
        is empty/absent or nothing resolves for this modality -- callers then fall back
        to ``_get_media_endpoint_for_agent`` (agent chain, then any-modality, then
        placeholder), so an empty caption list is byte-for-byte today's behaviour.

        ``agent_type``/``instance_name`` are accepted for call-site parity only; a
        caption list is an explicit endpoint order, not an agent-chain rotation, so
        they are not consulted.
        """
        req = _CAPTION_CAPABILITY[modality]
        absent = _CAPTION_ABSENT_DEFAULT[modality]
        for eid in list(self.agent_priorities.get('caption') or []):
            with self._lock:
                ep = self.endpoints.get(eid)
                if ep is None or not ep.enabled or not ep.api_base \
                        or not getattr(ep, req, absent):
                    continue  # stale/removed id, disabled, un-routable, or lacks modality -> drop
                cfg = ep.to_llm_cfg()
            return cfg
        return None

    def _get_media_endpoint_for_agent(self,
                                      agent_type: str,
                                      instance_name: Optional[str] = None,
                                      modality: str = 'image') -> Optional[dict]:
        """Return a *modality*-capable endpoint for captioning (generalizes _get_vision_endpoint_for_agent).

        Preference order:
          1. The instance's CURRENTLY-allocated endpoint, if it is itself capable of
             *modality* — so we never hop off the launcher endpoint that is already
             serving (and can serve) this conversation.
          2. The first *modality*-capable endpoint in the agent's rotated chain.
          3. Any enabled *modality*-capable endpoint as a last resort.

        Capability + absent-default come from the modality maps (Risk R3). When
        ``instance_name`` is given, the per-instance cursor rotates the chain so the
        resolved endpoint matches the agent's current allocation.
        """
        req = _CAPTION_CAPABILITY[modality]
        absent = _CAPTION_ABSENT_DEFAULT[modality]
        # (1) Prefer the instance's own current endpoint when it already supports the
        # modality — avoids an unnecessary switch to a different endpoint just for
        # captioning. Note: _last_endpoint_config does not store the capability flag, so
        # we resolve it from the live endpoint registry by matching api_base + model.
        if instance_name and self._pool is not None:
            inst = self._pool.get_instance(instance_name)
            cur_cfg = getattr(inst, '_last_endpoint_config', None) if inst is not None else None
            if isinstance(cur_cfg, dict):
                cur_base = normalize_api_base(cur_cfg.get('api_base') or cur_cfg.get('model_server', ''))
                cur_model = cur_cfg.get('model', '')
                with self._lock:
                    for ep in self.endpoints.values():
                        if not ep.enabled:
                            continue
                        if normalize_api_base(ep.api_base) == cur_base and ep.model == cur_model:
                            if getattr(ep, req, absent):
                                return ep.to_llm_cfg()
                            break  # current endpoint found but lacks modality → fall through

        # (2) First modality-capable endpoint in the agent's rotated chain.
        chain = self.get_endpoint_chain(agent_type, instance_name=instance_name)
        for cfg in chain:
            if cfg.get(req, absent):
                return cfg
        # (3) Fallback: any endpoint capable of this modality.
        return self._get_any_media_endpoint(modality)

    def _get_any_vision_endpoint(self) -> Optional[dict]:
        """Back-compat alias for ``_get_any_media_endpoint('image')``."""
        return self._get_any_media_endpoint('image')

    def _get_vision_endpoint_for_agent(self,
                                       agent_type: str,
                                       instance_name: Optional[str] = None) -> Optional[dict]:
        """Back-compat alias for ``_get_media_endpoint_for_agent(..., modality='image')``."""
        return self._get_media_endpoint_for_agent(agent_type, instance_name, modality='image')

    def caption_images(self, messages, agent_type: str = 'generalist', instance_name: Optional[str] = None) -> List:
        """Generate captions for uncaptioned images.

        Thin image-only wrapper over ``caption_media`` so existing image callers and
        tests stay green while audio/video share the same machinery.
        """
        return self.caption_media(messages, modalities=('image',), agent_type=agent_type, instance_name=instance_name)

    def caption_media(self,
                      messages,
                      modalities=('image',),
                      agent_type: str = 'generalist',
                      instance_name: Optional[str] = None) -> List:
        """Public entry: run the caption pass, then fire any media_gen-deferred VRAM restore.

        BUG_0554 ordering contract (M -> MG -> Cap -> M): media_gen defers its state/model
        restore when the caption pass will run, handing the restore to this router. The
        finally fires it on EVERY exit path — after captioning (happy path), on skip paths
        (mode off / native modality / nothing uncaptioned) and on exception — so the freed
        VRAM can never be stranded and the restore timing is unchanged when captioning
        never defers anything.
        """
        try:
            return self._caption_media_impl(messages, modalities=modalities,
                                            agent_type=agent_type, instance_name=instance_name)
        finally:
            self._fire_deferred_vram_restore(instance_name)

    def _caption_media_impl(self,
                            messages,
                            modalities=('image',),
                            agent_type: str = 'generalist',
                            instance_name: Optional[str] = None) -> List:
        """Generate captions for uncaptioned image/audio/video items (unified media gate).

        Generalizes ``caption_images`` to all media modalities. The caption trigger is
        capability-driven, evaluated per modality:
          * ``image_caption_mode == 'off'``    -> no captioning at all.
          * ``'auto'`` + the ACTIVE endpoint is capable of that modality -> skip it
            (the model reads the raw media; no caption cost).
          * ``'auto'`` + active endpoint LACKS that modality, OR ``'always'``,
            and the item has no (or placeholder) caption -> go to the Captioner
            (``agent_priorities['caption']`` omni endpoint) and apply the caption.

        ``image_caption_mode`` is the single unified media-caption gate (D2) — no new
        setting. Captions are written to ``item['caption']``/``item.caption`` in place
        so they survive retries and reach the adapter's gate-closed branches (which emit
        ``[Modality] <caption>`` instead of a bare ``[Modality file: path]``).

        One caption endpoint cfg is resolved per modality; items whose cfg is identical
        are batched into a single side-call group, so one omni endpoint serving all
        modalities reuses one sticky-slot acquire + autoloader KV guard (R5). A modality
        whose resolver returns None gets that modality's placeholder on its uncaptioned
        items (safe degradation, R9). The captioner is a direct ``get_chat_model`` side
        call on a fresh conversation, so captioning never re-enters itself (R1).

        Slot participation (side-call rule, unchanged from image captioning): when the
        resolved endpoint is conc=0, the owning instance's sticky slot is synced BEFORE
        any HTTP fires; a sync failure RE-RAISES (best-effort callers catch and degrade
        to placeholders). On an autoloader endpoint with state-save enabled, the
        instance KV state is saved before and restored after each caption group.

        Args:
            messages: List of Message objects (may contain image/audio/video items).
            modalities: Iterable of ContentItem field names to caption — any subset of
                {'image','audio','video'}. Defaults to image-only (== caption_images).
            agent_type: Agent type used for endpoint resolution.
            instance_name: Optional owning instance name — enables sticky-slot
                participation and the autoloader KV guard. When absent, captioning
                proceeds exactly as before (no slot interaction).

        Returns:
            The (mutated) message list with captions attached to the media items.
        """
        modalities = set(modalities or ('image',))
        # ── Unified media caption mode gate (auto/always/off) ───────────────────
        # Runs BEFORE any sticky-slot / KV-guard machinery so a skip produces zero
        # slot/KV side effects. All caption triggers (pre-LLM, compression) funnel here.
        mode = self._normalized_caption_mode(self._pool)
        if mode == 'off':
            logger.debug("[APIRouter] Media captioning skipped — mode='off'")
            return messages

        # ── auto: drop modalities the ACTIVE endpoint already handles natively ──
        # (capability-driven skip). Then clear falsy / placeholder captions on the
        # modalities that still need captioning so previously-failed '[Audio]'/
        # '[Video]'/'[Image]' items re-caption. mode=='always' keeps today's behavior:
        # it neither skips nor clears, so good captions and failed placeholders stay.
        if mode == 'auto':
            for m in list(modalities):
                if self._active_endpoint_handles_modality(instance_name, agent_type, m):
                    modalities.discard(m)
                    logger.debug(f"[APIRouter] {m} captioning skipped (mode='auto') — active endpoint "
                                 f"for '{instance_name}' handles {m} natively")
            for m in modalities:
                placeholder = _CAPTION_PLACEHOLDERS[m]
                for msg in messages:
                    items = msg.content if isinstance(msg.content, list) else []
                    for item in items:
                        media_val = item.get(m) if isinstance(item, dict) else getattr(item, m, None)
                        if not media_val:
                            continue
                        existing = item.get('caption') if isinstance(item, dict) else getattr(item, 'caption', None)
                        if not existing or existing == placeholder:
                            if isinstance(item, dict):
                                item['caption'] = ''
                            else:
                                item.caption = ''

        if not modalities:
            logger.debug('[APIRouter] Captioning skipped — active endpoint handles all requested modalities')
            return messages
        if not self._has_uncaptioned_media(messages, modalities):
            # Observability: make the "already captioned → skip" path visible so a
            # redundant re-caption (or its absence) is diagnosable from the console.
            logger.debug('[APIRouter] Captioning skipped — no uncaptioned media present')
            return messages

        # Resolve ONE caption endpoint cfg per modality and group uncaptioned items by
        # cfg identity, so a single omni endpoint serving every modality reuses one
        # slot-sync + KV guard (R5). A modality with no resolver gets its placeholder.
        groups = {}  # key=(norm_base, model) -> {'cfg': cfg, 'items': [(msg_idx, item_idx, media_val, modality)]}
        order = []  # preserve deterministic modality order for log/diagnostic stability
        for m in sorted(modalities):
            # Prefer an explicit caption-endpoint list (agent_priorities['caption']);
            # fall back to the agent-chain / any-modality resolution when empty/absent,
            # so an unconfigured caption list is byte-for-byte today's behaviour.
            cfg = self._get_caption_endpoint_cfg(agent_type, instance_name=instance_name, modality=m) \
                or self._get_media_endpoint_for_agent(agent_type, instance_name=instance_name, modality=m)
            if not cfg:
                self._write_media_placeholders(messages, m)
                continue
            key = (normalize_api_base(cfg.get('api_base') or cfg.get('model_server', '')), cfg.get('model', ''))
            if key not in groups:
                groups[key] = {'cfg': cfg, 'items': []}
                order.append(key)
            for msg_idx, msg in enumerate(messages):
                items = msg.content if isinstance(msg.content, list) else []
                for item_idx, item in enumerate(items):
                    media_val = item.get(m) if isinstance(item, dict) else getattr(item, m, None)
                    existing = item.get('caption') if isinstance(item, dict) else getattr(item, 'caption', None)
                    if media_val and not existing:
                        groups[key]['items'].append((msg_idx, item_idx, media_val, m))

        for key in order:
            group = groups[key]
            self._caption_media_group(messages, group['cfg'], group['items'], instance_name)
        return messages

    def _write_media_placeholders(self, messages, modality: str) -> None:
        """Stamp ``modality``'s placeholder onto uncaptioned items of that modality.

        Used when no caption endpoint resolves for the modality (R9): today's
        '[Image]' degradation, generalized per modality.
        """
        placeholder = _CAPTION_PLACEHOLDERS[modality]
        logger.warning(f'[APIRouter] No {modality}-capable caption endpoint found — replacing uncaptioned '
                       f'{modality} items with placeholders')
        for msg in messages:
            items = msg.content if isinstance(msg.content, list) else []
            for item in items:
                media_val = item.get(modality) if isinstance(item, dict) else getattr(item, modality, None)
                existing = item.get('caption') if isinstance(item, dict) else getattr(item, 'caption', None)
                if media_val and not existing:
                    if isinstance(item, dict):
                        item['caption'] = placeholder
                    else:
                        item.caption = placeholder

    def _caption_media_group(self, messages, cfg: dict, items, instance_name: Optional[str]) -> None:
        """Caption a batch of media items via ONE resolved endpoint (the side-call loop).

        Preserves the proven image-caption side-call discipline verbatim, keyed off
        *cfg*: when the endpoint is conc=0 the owning instance's sticky slot is
        acquired-or-kept BEFORE any HTTP fires (a sync failure RE-RAISES); on an
        autoloader endpoint with state_save_enabled the instance KV is saved before the
        loop and restored in a finally (even on exception). Each item is captioned with
        its modality-specific prompt; any failure — including a breaker-open base —
        degrades to that modality's placeholder, never hard-failing (R8). The captioner
        is a direct ``get_chat_model(cfg).chat`` on a fresh single-message conversation,
        so it does NOT run the agent turn loop and cannot re-enter captioning (R1).

        items: list of ``(msg_idx, item_idx, media_val, modality)``. Captions are
        patched back into ``messages[msg_idx].content[item_idx].caption`` in place.
        """
        if not items:
            return

        from agent_cascade.llm import get_chat_model
        from agent_cascade.llm.schema import ContentItem, Message

        # Observability: unambiguous "caption triggered" marker — fires only when a real
        # caption call is about to be made (NOT the already-captioned / native-skip path).
        _cap_model = cfg.get('model', 'unknown')
        logger.info(f"[APIRouter] Captioning {len(items)} media item(s) via caption endpoint "
                    f"model='{_cap_model}' instance={instance_name or '-'}")

        # ── Side-call slot sync: acquire-or-keep, NEVER drop. ──
        _caption_instance = None
        if instance_name and self._pool:
            _caption_instance = self._pool.get_instance(instance_name)
            if _caption_instance is not None:
                try:
                    _vbase = cfg.get('api_base') or cfg.get('model_server', 'unknown')
                    with self._lock:
                        _vconc = None
                        for ep in self.endpoints.values():
                            if ep.enabled and normalize_api_base(ep.api_base) == normalize_api_base(_vbase) \
                                    and ep.model == cfg.get('model'):
                                _vconc = ep.concurrency_limit
                                break
                    if _vconc is None:
                        # Unmatched endpoint (e.g. Tier-4 default): conservative sequential,
                        # mirroring get_effective_concurrency — the slot must gate this call.
                        _vconc = 0
                    if _vconc == 0:
                        self.sync_sticky_slot(
                            _caption_instance,
                            desired_key='_shared_sequential_slot_',
                            origin='sidecall:caption',
                        )
                except AgentTerminatedError:
                    raise
                except Exception as e:
                    # Sync failure must NOT be swallowed (same policy as call_with_fallback):
                    # continuing would fire the caption HTTP at a conc=0 endpoint without
                    # holding the shared slot — ungated. Best-effort callers (compression
                    # handler) catch this and degrade to placeholders; the pre-LLM caption
                    # path fails the turn rather than trashing the model.
                    logger.error(
                        f"[APIRouter] Caption slot sync failed for '{instance_name}': {e}",
                        exc_info=True,
                    )
                    raise

        # ── Autoloader KV guard: save KV before the cold request, restore in finally. ──
        _kv_saved = False
        if _caption_instance is not None and cfg.get('state_save_enabled'):
            try:
                from agent_cascade.state_ops import save_instance_state
                save_instance_state(_caption_instance)
                _kv_saved = True
            except Exception as e:
                logger.debug(f"[APIRouter] Pre-caption KV save failed (non-fatal): {e}")

        # Process each item individually for accurate, per-modality captions.
        all_captions = {}  # key = (msg_idx, item_idx) -> caption text
        try:
            for msg_idx, item_idx, media_val, modality in items:
                try:
                    # ── Never fire a captioning call at a breaker-open base (R8): skip the
                    # busy endpoint and fall through to the placeholder, like any failure.
                    _vbase = cfg.get('api_base') or cfg.get('model_server', 'unknown')
                    if self._breaker_is_open(_vbase):
                        logger.info(f"[APIRouter] Server busy — skipping {modality} captioning at {_vbase} "
                                    f"(breaker open); using placeholder.")
                        raise RuntimeError(f"Server busy (breaker open) at {_vbase}")
                    chat_model = get_chat_model(cfg)
                    # Build the captioner message from the RAW value (audio may be a
                    # str path OR a base64 dict, video may be a list); the omni
                    # adapter does its own encoding (R6) — do NOT pre-encode here.
                    cap_msg = Message(role='user',
                                      content=[
                                          ContentItem(text=_CAPTION_PROMPTS[modality]),
                                          ContentItem(**{modality: media_val}),
                                      ])
                    result_iter = chat_model.chat(
                        messages=[cap_msg],
                        stream=True,
                        delta_stream=False,
                        extra_generate_cfg=cfg,
                    )
                    # Consume the generator to get the final response.
                    last_chunk = None
                    for chunk in result_iter:
                        last_chunk = chunk
                    if last_chunk and len(last_chunk) > 0:
                        caption_text = ''
                        for m in last_chunk:
                            # Handle both Message objects and dicts returned by chat models.
                            content = getattr(m, 'content', None) or (m.get('content') if isinstance(m, dict) else None)
                            if isinstance(content, str):
                                caption_text += content
                            elif isinstance(content, list):
                                for ci in content:
                                    txt = getattr(ci, 'text', '') or (ci.get('text') if isinstance(ci, dict) else '')
                                    if txt:
                                        caption_text += txt
                        # Reuse the shared caption-length cap (D3/R7) so a long audio
                        # transcript can't flood the context.
                        caption_text = caption_text.strip()[:MAX_CAPTION_LENGTH]
                    else:
                        caption_text = _CAPTION_PLACEHOLDERS[modality]
                except Exception as e:
                    logger.warning(f"[APIRouter] Failed to generate {modality} caption: {e}")
                    caption_text = _CAPTION_PLACEHOLDERS[modality]

                all_captions[(msg_idx, item_idx)] = caption_text
        finally:
            # ── Autoloader KV guard restore: put the saved KV state back after the loop
            # so the agent's conversation KV survives the cold caption request — even
            # when a caption exception escaped the per-item try.
            if _kv_saved and _caption_instance is not None \
                    and getattr(_caption_instance, '_slot_release', None) is not None:
                # Slot-ownership gate: the side-call slot sync above guarantees the
                # instance holds the shared conc=0 slot for this restore — restoring to
                # its stale _last_endpoint_config could instead load onto an endpoint we
                # don't own and evict a live sibling's resident model. Skip if no slot.
                try:
                    from agent_cascade.state_ops import restore_instance_state
                    restore_instance_state(_caption_instance)
                except Exception as e:
                    logger.warning(f"[APIRouter] Post-caption KV restore failed (non-fatal): {e}")

        # Patch captions back into messages in-place.
        for msg_idx, item_idx, _, modality in items:
            caption = all_captions.get((msg_idx, item_idx), _CAPTION_PLACEHOLDERS[modality])
            items_list = messages[msg_idx].content if isinstance(messages[msg_idx].content, list) else []
            if item_idx < len(items_list):
                item = items_list[item_idx]
                if isinstance(item, dict):
                    item['caption'] = caption
                else:
                    item.caption = caption

        logger.info(f"[APIRouter] Captioned {len(items)} media item(s) for capability fallback")

    # ── Persistence ──────────────────────────────────────────────────────

    def _tmp_path(self) -> Path:
        """Sibling temp-file path used for the atomic write (same dir as the primary)."""
        return self._config_path.with_suffix(self._config_path.suffix + '.tmp')

    def _backup_path(self) -> Path:
        """Path of the one-generation backup, e.g. api_endpoints.json.bak."""
        return self._config_path.with_suffix(self._config_path.suffix + '.bak')

    def has_default_llm_cfg(self) -> bool:
        """True if the persisted config file contains a non-empty ``default_llm_cfg``.

        Public API for the settings-migration handler, which needs to know whether the
        LLM config is already seeded without reaching into ``_config_path`` itself. An
        unreadable file is treated as "no LLM config" so migration seeds it.
        """
        try:
            if not self._config_path.exists():
                return False
            data = json.loads(self._config_path.read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError):
            return False
        return isinstance(data, dict) and bool(data.get('default_llm_cfg'))

    def _save(self):
        """Persist config to disk (atomic write + one .bak generation).

        config/api_endpoints.json is gitignored, so a truncated write is unrecoverable
        from version control. Write to a sibling .tmp, fsync it, copy the current file to
        .bak, then os.replace() into position — os.replace is atomic on both POSIX and
        Windows, so a reader never observes a partially written config.
        """
        try:
            # Hard guard (BUG_0296): a pytest process must never overwrite the LIVE config.
            if is_test_process() and is_live_api_endpoints_path(self._config_path):
                logger.error('[APIRouter] Refusing to WRITE the LIVE api_endpoints.json from a '
                             f'test process ({self._config_path}); save skipped')
                return
            self._config_dir.mkdir(parents=True, exist_ok=True)
            data = {
                'endpoints': [ep.to_dict() for ep in self.endpoints.values()],
                'agent_priorities': self.agent_priorities,
                'agent_types_with_priorities': list(self._agent_types_with_priorities),
                # General Settings LLM config (model, api_base, api_key, sampling, log_api_post, ...).
                # Persisted so a restart restores the exact config the UI last saved. api_key is
                # sensitive and lives only in this gitignored file — never in logs.
                'default_llm_cfg': self.default_llm_cfg if self.default_llm_cfg else {},
            }
            # Same directory as the primary so os.replace stays on one filesystem.
            atomic_write_json(self._config_path, data, tmp_path=self._tmp_path())
            # Bump ONLY the revision counter(s) of the bucket(s) that actually changed:
            # endpoint/priority mutations advance endpoints_revision; a default_llm_cfg change
            # advances settings_revision. (Decoupled so the two counters don't drift together.)
            from agent_cascade.runtime_state import state as _runtime_state
            if self._dirty_endpoints:
                _runtime_state.bump_endpoints_revision()
                self._dirty_endpoints = False
            if self._dirty_llm_cfg:
                _runtime_state.bump_settings_revision()
                self._dirty_llm_cfg = False
        except Exception as e:
            logger.error(f"[APIRouter] Failed to save config: {e}")

    def _normalize_agent_priorities(self, priorities: dict) -> dict:
        """
        Normalize agent_priorities dict to remove case-insensitive duplicate keys.

        When both 'Coder' and 'coder' exist, keeps the first one encountered
        (typically PascalCase from frontend). This prevents double entries in UI.

        Args:
            priorities: Raw agent_priorities dict that may have duplicates

        Returns:
            Normalized dict with only one key per agent type (case-insensitive)
        """
        # Validate: all values must be lists of endpoint IDs. Malformed entries (e.g., ints)
        # from corrupted or hand-edited config files would crash _resolve_own_endpoints later
        # (it iterates self.agent_priorities.get(...)). Drop them with a warning.
        validated = {}
        for key, value in priorities.items():
            if not isinstance(value, list):
                logger.warning(f"[APIRouter._normalize_agent_priorities] Invalid priority value for "
                               f"{key!r}: {value!r} (expected list). Skipping.")
                continue
            validated[key] = value
        priorities = validated

        normalized = {}
        seen_lower = {}  # Maps lowercase key -> canonical key to track which we kept

        for key, value in priorities.items():
            if not key:
                continue

            key_lower = key.lower()
            if key_lower not in seen_lower:
                # First occurrence - keep it
                normalized[key] = value
                seen_lower[key_lower] = key
            # Else: duplicate found, skip this one (keep the first)

        if len(normalized) != len(priorities):
            logger.info(f"[APIRouter] Normalized agent_priorities: {len(priorities)} keys → "
                        f"{len(normalized)} keys (removed {len(priorities) - len(normalized)} case duplicates)")

        return normalized

    def _filter_valid_priorities(self, priorities: dict) -> dict:
        """Drop invalid endpoint IDs from normalized priorities; drop empty lists.

        Shared by ``_load()`` and ``from_dict()`` so both config-load paths apply the same
        validation as ``set_agent_priorities()``: only live endpoint IDs or the
        ``USE_LAST_ENDPOINT`` sentinel survive.
        """
        filtered = {}
        dropped = 0
        for agent_type, ids in priorities.items():
            valid_ids = [
                eid for eid in ids
                if isinstance(eid, str) and (eid in self.endpoints or eid == USE_LAST_ENDPOINT)
            ]
            dropped += len(ids) - len(valid_ids)
            if valid_ids:
                filtered[agent_type] = valid_ids
        if dropped:
            logger.warning(f"[APIRouter] Dropped {dropped} invalid endpoint ID(s) from "
                           f"agent_priorities while loading config")
        return filtered

    def _types_with_real_priorities(self) -> set:
        """Agent types whose priority list contains at least one real endpoint.

        Sentinel-only ("Use Last Endpoint") lists opt into Tier 1.5 only and must not be
        Tier-3 (last-successful) eligible.
        """
        return {
            at for at, ids in self.agent_priorities.items()
            if any(eid != USE_LAST_ENDPOINT for eid in ids)
        }

    def _load(self):
        """Load config from disk if available.

        If the file does not exist, it is created with an empty default
        configuration and a warning is logged so the user knows to configure
        at least one LLM endpoint.

        Hard guard (BUG_0296): a pytest process must never read or create the LIVE
        single-instance config. Reading it would send real LLM traffic (the endpoint list is
        real), so a test that somehow resolves the live path simply keeps the
        ``default_llm_cfg`` it was constructed with.
        """
        if is_test_process() and is_live_api_endpoints_path(self._config_path):
            logger.error('[APIRouter] Refusing to load the LIVE api_endpoints.json from a test '
                         f'process ({self._config_path}); keeping the constructor config')
            return
        migrate_legacy_api_endpoints_config(self._config_dir)
        if not self._config_path.exists():
            # Auto-create with safe defaults on first startup.
            try:
                self._config_dir.mkdir(parents=True, exist_ok=True)
                default_config = {
                    'endpoints': [],
                    'agent_priorities': {},
                    'agent_types_with_priorities': [],
                }
                with open(self._config_path, 'w', encoding='utf-8') as f:
                    json.dump(default_config, f, indent=2)
                logger.warning('config/api_endpoints.json not found; created with empty default configuration. '
                               'Please configure at least one LLM endpoint.')
            except OSError as e:
                logger.error(f"[APIRouter] Failed to create config/api_endpoints.json: {e}")
            return
        # BUG_0060 / Layer 3b: config/api_endpoints.json is gitignored, so a truncated or
        # corrupted primary is unrecoverable from version control. _save() keeps one .bak
        # generation; use it when the primary cannot be read. An empty file counts as
        # unreadable too — a zero-length config is a failed write, not a valid config.
        data = self._read_config_file(self._config_path)
        source_path = self._config_path
        if data is None:
            bak_path = self._backup_path()
            data = self._read_config_file(bak_path)
            if data is None:
                # Both unreadable — keep the historical behaviour: log and start empty.
                logger.error(f"[APIRouter] Failed to load config from {self._config_path} "
                             f"(and no usable backup at {bak_path}). Starting with empty configuration.")
                return
            source_path = bak_path
            logger.warning(f"[APIRouter] Primary config {self._config_path} is unreadable; "
                           f"recovered configuration from backup {bak_path}.")
        try:
            for ep_data in data.get('endpoints', []):
                try:
                    ep = APIEndpoint.from_dict(ep_data)
                    self.endpoints[ep.id] = ep
                except Exception as e:
                    logger.error(f"[APIRouter] Failed to parse endpoint data: {e}")

            # Normalize agent_priorities to remove case-insensitive duplicates, then prune
            # invalid endpoint IDs via the shared helper (same rule as from_dict / set_agent_priorities).
            raw_priorities = data.get('agent_priorities', {})
            self.agent_priorities = self._filter_valid_priorities(
                self._normalize_agent_priorities(raw_priorities))
            real_priority_types = self._types_with_real_priorities()

            # Load tracking set for agent types that ever had endpoints configured.
            # This gates the Tier 3 (last-successful) fallback: agents with no configuration should go straight to global default.
            # For backward compatibility, if the field is missing (old config), we infer it from current priorities.
            raw_tracked = data.get('agent_types_with_priorities', [])
            if isinstance(raw_tracked, list) and raw_tracked:
                self._agent_types_with_priorities = set(raw_tracked) & real_priority_types
            else:
                # Backward compat: any agent type with current real priorities was configured
                self._agent_types_with_priorities = set(real_priority_types)

            # Restore the persisted General Settings LLM config so a restart recovers the
            # exact model/api_base/api_key/sampling/log_api_post the UI last saved.
            persisted_llm_cfg = data.get('default_llm_cfg')
            if isinstance(persisted_llm_cfg, dict):
                if self.default_llm_cfg is None:
                    self.default_llm_cfg = {}
                self.default_llm_cfg.update(persisted_llm_cfg)

            logger.info(f"[APIRouter] Loaded {len(self.endpoints)} endpoints from {source_path}")
        except Exception as e:
            logger.error(f"[APIRouter] Failed to load config from {source_path}: {e}")

    def _read_config_file(self, path) -> Optional[dict]:
        """Read and JSON-parse a config file. Returns None if missing/unreadable/not a dict.

        Never raises: _load() uses a None return to decide whether to fall back to the
        .bak generation, so an IO or decode error must be reported as "unusable", not
        propagated.
        """
        try:
            with open(path, 'r', encoding='utf-8-sig') as f:
                content = f.read().strip()
            if not content:
                return None
            data = json.loads(content)
        except Exception as e:
            logger.warning(f"[APIRouter] Could not read config file {path}: {e}")
            return None
        return data if isinstance(data, dict) else None

    # ── Serialization (for UI transport) ─────────────────────────────────

    def to_dict(self) -> dict:
        """Full serialization for WebSocket state broadcast."""
        return {
            'endpoints': [ep.to_dict() for ep in self.endpoints.values()],
            'agent_priorities': copy.deepcopy(self.agent_priorities),
        }

    def from_dict(self, data: dict):
        """
        Load full state from a dict (e.g. from UI update).

        Normalizes agent_priorities to prevent duplicate keys from case mismatches
        between frontend and backend updates.
        """
        with self._lock:
            # Parse endpoints into a temporary dict first — don't clear existing endpoints yet.
            # This prevents leaving the router in a corrupted (empty) state if parsing fails mid-way.
            new_endpoints = {}
            # BUG_0060: captured BEFORE the swap below — the zero-drop diagnostic needs to
            # compare against the pre-update generation.
            previous_endpoints = dict(self.endpoints)
            for ep_data in data.get('endpoints', []):
                try:
                    if isinstance(ep_data, dict):
                        existing = self.endpoints.get(ep_data.get('id'))
                        if existing is not None:
                            # Inherit keys absent from the payload (absent = transport
                            # artefact, not a user edit; a key present with value 0 is honoured).
                            for k, v in vars(existing).items():
                                if k not in ep_data:
                                    ep_data[k] = v
                    ep = APIEndpoint.from_dict(ep_data)
                    new_endpoints[ep.id] = ep
                except Exception as e:
                    logger.error(f"[APIRouter.from_dict] Failed to parse endpoint data: {e}")

            # Diagnostic only — never overrides the payload. 0 is a documented, user-selectable
            # value, so silently rewriting it to the previous value would misrepresent what the
            # UI holds. Logging makes "user typed 0" distinguishable from "something ate the
            # value" (see BUG_0060: the UI blur echo loop used to manufacture these zeros).
            for ep_id, new_ep in new_endpoints.items():
                old_ep = previous_endpoints.get(ep_id)
                if old_ep is None:
                    continue
                for k, new_val in vars(new_ep).items():
                    old_val = getattr(old_ep, k, None)
                    if isinstance(old_val, (int, float)) and not isinstance(old_val, bool) \
                            and isinstance(new_val, (int, float)) and not isinstance(new_val, bool) \
                            and old_val > 0 and new_val == 0:
                        logger.warning(
                            f"[APIRouter.from_dict] endpoint {new_ep.name!r} ({ep_id}): "
                            f"{k} {old_val} -> 0 (0 = auto; confirm this was intended)")

            # Swap atomically only after all parsing succeeds
            self.endpoints.clear()
            self.endpoints.update(new_endpoints)

            # FIX (health-state reset): a from_dict() call is an EXPLICIT user action
            # ("I fixed this endpoint in the UI"). The blacklist / failure counters are
            # keyed by (normalized_api_base, model); after a full endpoint-list replacement
            # every old key is stale, so a 2-hour blacklist or a 60s cooldown must NOT
            # survive — otherwise a "fixed" endpoint stays skipped for up to 7200s and the
            # user perceives the config change as ignored. Clear both dicts entirely.
            n_blacklist = len(self._endpoint_blacklist)
            n_failures = len(self._endpoint_failure_times)
            self._endpoint_blacklist.clear()
            self._endpoint_failure_times.clear()
            self._fleet_limiter.clear()

            # Also drop the last-successful endpoint (Tier-3 fallback source). It is a raw
            # llm_cfg captured from whatever endpoint last succeeded; if the user changed an
            # endpoint's model/api_base, that stale cfg would otherwise be offered as Tier-3
            # against a server that no longer serves it. Clearing forces re-validation on the
            # next successful call (which re-captures a fresh cfg).
            had_last_success = self._last_successful_endpoint_cfg is not None
            self._last_successful_endpoint_cfg = None

            if n_blacklist > 0 or n_failures > 0 or had_last_success:
                logger.info(f"[APIRouter] from_dict: cleared {n_blacklist} blacklist entries, "
                            f"{n_failures} failure counters" +
                            (', last-successful endpoint' if had_last_success else ''))

            # Normalize/prune agent_priorities via the shared helper; only agent types with
            # at least one REAL endpoint are Tier-3 (last-successful) eligible.
            raw_priorities = data.get('agent_priorities', {})
            self.agent_priorities = self._filter_valid_priorities(
                self._normalize_agent_priorities(raw_priorities))
            self._agent_types_with_priorities = self._types_with_real_priorities()

            # BUG_0570: the whole priority map was just replaced by a bulk config reload —
            # re-arm the edge-triggered Tier-3 skip log for all agent types.
            self._clear_tier3_skip_logging()

            ep_ids = list(self.endpoints.keys())

            # FIX (trigger a): the per-instance endpoint cursor is a POSITIONAL index into the
            # tier chain, and from_dict() rebuilds self.endpoints / agent_priorities — so any
            # stale positional cursor now points at the WRONG endpoint. Reset ALL instance
            # cursors under the lock so a config change never leaves a dangling rotation behind.
            self._reset_instance_cursors('[APIRouter.from_dict] Endpoint config changed')

            logger.info(f"[APIRouter.from_dict] Updated: {len(self.endpoints)} endpoints "
                        f"({ep_ids}) with "
                f"{len(self.agent_priorities)} priority mappings: "
                f"{dict(self.agent_priorities)}")
            self._dirty_endpoints = True
            self._save()

    def update_default_llm_cfg(self, new_cfg: dict):
        """
        Update the default fallback config (from General Settings changes).

        Note: This is a partial update — only keys present in new_cfg are updated.
        Keys removed from the UI will persist in default_llm_cfg until explicitly overwritten.
        """
        with self._lock:
            # Defensive: ensure default_llm_cfg is not None
            if self.default_llm_cfg is None:
                self.default_llm_cfg = {}

            # Log which keys are being updated (for debugging config propagation issues)
            # Only keys present in new_cfg are checked; keys removed from the UI persist in default_llm_cfg
            changed_keys = [
                k for k in new_cfg if k not in self.default_llm_cfg or self.default_llm_cfg[k] != new_cfg[k]
            ]
            if changed_keys:
                logger.info(f"[APIRouter.update_default_llm_cfg] Updating {len(changed_keys)} keys: {changed_keys}")
            self.default_llm_cfg.update(new_cfg)
            # Persist so a restart restores the exact General Settings LLM config.
            self._dirty_llm_cfg = True
            self._save()

    def is_waiting(self, agent_name: str) -> bool:
        """Check if an agent instance is currently waiting for a slot in the FIFO queue."""
        for pool in self.scheduler._pools.values():
            status = pool.get_status()
            for waiter in status.get('waiters', []):
                if waiter.get('instance_name') == agent_name:
                    return True
        return False
