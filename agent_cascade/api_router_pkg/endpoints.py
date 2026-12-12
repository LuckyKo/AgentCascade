"""API endpoint config: initializer, constants, APIEndpoint dataclass, repeat-penalty helper.

Moved verbatim from api_router.py (Phase 3a pure-move refactor).
"""

import json
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Optional


class _AppLoggerProxy:
    """Late-bound delegate to agent_cascade.log.logger (same pattern as slot_queue/scheduler)."""
    __slots__ = ()

    def __getattr__(self, name):
        from agent_cascade.log import logger as _live
        return getattr(_live, name)


logger = _AppLoggerProxy()


#: File stem of the endpoint config (``api_endpoints.json`` / ``api_endpoints_<id>.json``).
API_ENDPOINTS_STEM = 'api_endpoints'


def project_config_dir() -> Path:
    """The REAL (live) config directory, i.e. ``<project root>/config``.

    This file lives in ``api_router_pkg/`` — two levels below the project root — so it needs
    ``parent.parent.parent`` to reach it (verified: the original monolith's ``parent.parent``
    resolved to ``N:\\work\\WD\\AgentCascade``, where ``config/`` with ``secrets.json`` lives).
    """
    return Path(__file__).resolve().parent.parent.parent / 'config'


def is_test_process() -> bool:
    """True when the current process is pytest.

    Used to make the LIVE config unreachable from tests: a test process must never read the
    live endpoint list (that would send real LLM traffic) and must never write it.
    """
    return 'pytest' in sys.modules


def is_live_api_endpoints_path(path) -> bool:
    """True if ``path`` is the live single-instance config (``<project>/config/api_endpoints.json``)."""
    p = Path(path)
    return (p.name == f'{API_ENDPOINTS_STEM}.json'
            and p.parent.resolve() == project_config_dir().resolve())


def api_endpoints_config_path(config_dir) -> Path:
    """Path of the endpoint config inside ``config_dir``, instance-scoped when an instance ID is set.

    Same rule as ``pool_settings``: single-instance mode keeps ``api_endpoints.json``; a named
    instance (including every pytest process, whose conftest sets ``test_<pid>``) uses
    ``api_endpoints_<instance_id>.json``. Tests therefore cannot open the live file even when the
    ``AGENT_CASCADE_TEST_CONFIG_DIR`` redirect is missing (BUG_0296).
    """
    from agent_cascade.instance_id import instance_scoped_filename

    return Path(config_dir) / instance_scoped_filename(API_ENDPOINTS_STEM)


def migrate_legacy_api_endpoints_config(config_dir) -> bool:
    """Copy a legacy single-instance ``api_endpoints.json`` to the instance-scoped name.

    Named instances used to share the single-instance file. After the instance-scoped rename
    such a deployment would find no config and silently start with zero endpoints, so the first
    load copies the legacy file across (the original is left untouched).

    Never runs under pytest: there the legacy path may be the LIVE file, and tests must not
    read it (BUG_0296). Returns True when a copy was made.
    """
    if is_test_process():
        return False
    legacy = Path(config_dir) / f'{API_ENDPOINTS_STEM}.json'
    scoped = api_endpoints_config_path(config_dir)
    if scoped == legacy or scoped.exists() or not legacy.exists():
        return False
    try:
        import shutil

        scoped.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(legacy, scoped)
    except OSError as e:
        logger.error(f"[INIT] Failed to migrate {legacy} -> {scoped}: {e}")
        return False
    logger.info(f"[INIT] Instance-scoped endpoint config created from {legacy} -> {scoped}")
    return True


def ensure_api_endpoints_config(config_dir: Optional[str] = None) -> bool:
    """
    Ensure api_endpoints.json exists at startup without instantiating APIRouter.

    Returns True if the file already existed or was created successfully, False on failure.
    """
    try:
        config_path = api_endpoints_config_path(
            config_dir if config_dir is not None else project_config_dir())

        # Hard guard: a test process must never create (or read) the live endpoint config.
        if is_test_process() and is_live_api_endpoints_path(config_path):
            logger.error('[INIT] Refusing to touch the LIVE api_endpoints.json from a test process')
            return False

        migrate_legacy_api_endpoints_config(config_path.parent)

        if config_path.exists():
            return True

        config_path.parent.mkdir(parents=True, exist_ok=True)
        default_config = {
            'endpoints': [],
            'agent_priorities': {},
            'agent_types_with_priorities': [],
        }
        with open(config_path, 'w', encoding='utf-8') as f:
            json.dump(default_config, f, indent=2)

        logger.warning(
            f'{config_path} not found; created with empty default configuration. '
            'Please configure at least one LLM endpoint.'
        )
        return True
    except OSError as e:
        logger.error('[INIT] Failed to create the endpoint config: %s', e)
        return False

MAX_CAPTION_LENGTH = 300              # Maximum length for image captions generated by vision model
RATE_LIMIT_WINDOW_SECONDS = 60        # Sliding window (seconds) for per-endpoint rate-limit tracking

# Canonical agent type mapping for case-insensitive normalization and idempotency
# Maps lowercase agent types to their canonical PascalCase form
CANONICAL_AGENT_TYPES: Dict[str, str] = {
    'coder': 'Coder',
    'researcher': 'Researcher',
    'orchestrator': 'Orchestrator',
    'security': 'Security',
    'writer': 'Writer',
    'reviewer': 'Reviewer',
    'compressor': 'Compressor',
    'generalist': 'Generalist',
}


# ── Data Models ──────────────────────────────────────────────────────────────

@dataclass
class APIEndpoint:
    """A single LLM API endpoint configuration."""
    id: str = ''                       # UUID, auto-generated if empty
    name: str = 'Unnamed Endpoint'     # Human-friendly label
    api_base: str = ''                 # e.g. "http://localhost:1234/v1"
    api_key: str = 'EMPTY'             # API key (may be "EMPTY" for local)
    model: str = ''                    # Model name/ID
    model_type: str = 'auto'           # 'auto' = backend auto-deduces client; else an LLM_REGISTRY key
    enabled: bool = True               # Toggle on/off without deleting
    max_retries: int = 1               # Per-endpoint retry count before moving to next
    concurrency_limit: int = -1        # -1 = unlimited, 0 = sequential delegation, 1+ = max parallel requests
    max_input_tokens: int = 0          # 0 = unlimited/auto, 1+ = specific limit for this model
    rate_limit_rpm: int = 0            # Rate limit in requests per minute (0 = unlimited)
    rate_limit_tpm: int = 0            # Rate limit in tokens per minute (0 = unlimited)

    # ── Sampler parameters (per-endpoint overrides) ──────────────────────
    temperature: float = 0.0           # 0.0 = use global/default
    top_p: float = 0.0                 # 0.0 = use global/default
    top_k: int = 0                     # 0 = use global/default
    min_p: float = 0.0                 # 0.0 = use global/default
    repeat_penalty: float = 0.0        # 0.0 = use global/default
    presence_penalty: float = 0.0      # 0.0 = use global/default
    frequency_penalty: float = 0.0     # 0.0 = use global/default
    max_tokens: int = 0                # 0 = use global/default

    vision_enabled: bool = True        # Whether this endpoint supports vision
    # Per-modality capability flags. audio/video default False so every existing
    # endpoint/config behaves exactly as today. Consumed at runtime by
    # QwenVLChatAtOAI._audio_input_enabled / _video_input_enabled via the merged
    # generate_cfg. Other consumers: to_llm_cfg emission, the UI endpoint-editor
    # toggles (web_ui/app.js), and the caption-endpoint selector
    # (router._get_caption_endpoint_cfg, which keys off the per-modality capability map).
    audio_enabled: bool = False        # Whether this endpoint accepts audio input
    video_enabled: bool = False        # Whether this endpoint accepts video input
    # Gates echoing of Gemini `thought_signature` on request-build (BUG_0543). Read at runtime
    # by the LLM clients via cfg/generate_cfg['supports_thought_signature']. Defaults False so
    # every existing endpoint behaves exactly as today.
    supports_thought_signature: bool = False
    use_custom_sampling: bool = False  # Master toggle — if False, all sampler params above are ignored
    state_save_enabled: bool = False   # Enable KV cache state save/restore (autoloader only)

    # Per-endpoint reasoning effort. One of REASONING_EFFORT_VALUES
    # ("none"/"low"/"medium"/"high"/"xhigh"). "none" (default) = param not sent,
    # so the model uses its default behavior. Only meaningful for backends that
    # support `reasoning_effort` (e.g., OpenAI o1/o3); others ignore it or 400.
    reasoning_effort: str = 'none'

    # Extra request-body params merged verbatim into the chat/completion POST body
    # (e.g. {"safety_identifier": "<stable-opaque-token>"} for providers that require it).
    # Empty/absent = nothing extra sent (byte-identical to today). Accepts a dict or a JSON string.
    extra_body: dict = field(default_factory=dict)

    # ── Cost / pricing (accounting-only, per 1M tokens in USD) ─────────────
    # Used ONLY to compute session spend for the telemetry cost line; never sent
    # to the provider. All 0.0 = unpriced (feature is off for this endpoint and
    # no cost is reported). ``cache_write_per_m`` is inert on OpenAI-compatible
    # backends (they report no separate cache-creation tokens).
    input_per_m: float = 0.0             # non-cached input $/1M tokens
    output_per_m: float = 0.0            # completion output $/1M tokens
    cache_read_per_m: float = 0.0        # cached-prompt (cache read) $/1M tokens
    cache_write_per_m: float = 0.0       # cache-creation $/1M tokens (OpenAI-compat: 0)

    def __post_init__(self):
        if not self.id:
            self.id = str(uuid.uuid4())

    def to_llm_cfg(self) -> dict:
        """Convert to the llm_cfg dict format used by agent_cascade.

        When use_custom_sampling is True, per-endpoint sampler parameters are included.
        Only non-zero values override — zero/empty sentinel values mean "use global/default".

        A ``model_type`` of ``'auto'`` is resolved here to a concrete ``LLM_REGISTRY``
        key from ``model`` + ``api_base`` before emission. Consumers (compression vision
        check, capability routing) read this PRE-instantiation cfg, so they must never see
        the ``'auto'`` sentinel. Resolution must not raise — this runs on routing/display
        paths without per-endpoint error handling — so an un-deducible endpoint falls back
        to the historical OpenAI-compatible default and only logs. ``self`` is not mutated.
        """
        # Resolve the 'auto' sentinel to a concrete backend (see docstring). Lazy import
        # mirrors the existing style and keeps llm's heavy class imports off module load.
        model_type = self.model_type
        if model_type == 'auto':
            from agent_cascade.llm import deduce_model_type
            try:
                model_type = deduce_model_type(
                    {'model': self.model, 'model_server': self.api_base})
            except ValueError as e:
                logger.warning(
                    f"[endpoints] endpoint '{self.name}': model_type 'auto' is "
                    f"undeducible from model='{self.model}' / api_base='{self.api_base}' "
                    f"({e}); falling back to 'qwenvl_oai'")
                model_type = 'qwenvl_oai'

        cfg = {
            'model': self.model,
            'model_server': self.api_base,
            'api_base': self.api_base,
            'api_key': self.api_key,
            'model_type': model_type,
            'max_input_tokens': self.max_input_tokens,
            # NOTE: max_retries intentionally excluded — endpoint retry config controls L2 (API router) only.
            # L1 retries are disabled (see llm/base.py). Including this here was the source of coupling.
            'vision_enabled': self.vision_enabled,  # Vision capability flag for routing decisions
            'audio_enabled': self.audio_enabled,    # consumed at runtime by QwenVLChatAtOAI._audio_input_enabled
            'video_enabled': self.video_enabled,    # consumed at runtime by QwenVLChatAtOAI._video_input_enabled
            'state_save_enabled': self.state_save_enabled,  # KV cache state save/restore toggle (autoloader only)
            'supports_thought_signature': self.supports_thought_signature,  # gates Gemini thought_signature echo (BUG_0543); falsy = off
        }

        # Signal to _build_merged_cfg whether custom sampling is enabled for this endpoint.
        # When disabled, the merge should strip stale sampling params from lower layers
        # (template defaults / UI overrides) so they don't leak into the LLM call.
        cfg['_use_custom_sampling'] = self.use_custom_sampling

        # Per-endpoint reasoning effort (independent of custom sampling).
        # "none"/invalid → param omitted; "xhigh" maps to "high" at the API level.
        from agent_cascade.settings import REASONING_EFFORT_VALUES
        effort = str(self.reasoning_effort or 'none')
        if effort in REASONING_EFFORT_VALUES and effort != 'none':
            cfg['reasoning_effort'] = 'high' if effort == 'xhigh' else effort

        # Extra request-body params (e.g. {"safety_identifier": "..."} for providers that
        # require it). Emitted independently of custom sampling, like reasoning_effort.
        # Only when non-empty → endpoints without it stay byte-identical to today. Accepts a
        # dict or a JSON string (update_endpoint stores whatever the PUT sends with no coercion,
        # so normalize defensively; the wire value must always be a dict).
        if self.extra_body:
            eb = self.extra_body
            if isinstance(eb, str):
                try:
                    eb = json.loads(eb)
                except ValueError as e:
                    logger.warning(
                        f"[endpoints] endpoint '{self.name}': "
                        f"extra_body is not valid JSON, ignoring: {e}")
                    eb = None
            if isinstance(eb, dict) and eb:
                cfg['extra_body'] = eb

        if self.use_custom_sampling:
            # Only include non-zero sampler params (zero = "use default")
            # Using != 0 consistently so negative values are also captured where valid
            if self.temperature != 0:
                cfg['temperature'] = self.temperature
            if self.top_p != 0:
                cfg['top_p'] = self.top_p
            if self.top_k != 0:
                cfg['top_k'] = self.top_k
            if self.min_p != 0:
                cfg['min_p'] = self.min_p
            rp = self.repeat_penalty
            if rp != 0:
                _normalize_repeat_penalty(cfg, 'repeat_penalty', rp)
            if self.presence_penalty != 0:
                cfg['presence_penalty'] = self.presence_penalty
            if self.frequency_penalty != 0:
                cfg['frequency_penalty'] = self.frequency_penalty
            if self.max_tokens != 0:
                cfg['max_tokens'] = self.max_tokens

        return cfg

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> 'APIEndpoint':
        if not isinstance(data, dict):
            return cls()
        # Filter to only known fields to prevent TypeError on unexpected keys
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)

def _normalize_repeat_penalty(cfg: dict, key: str = 'repeat_penalty', val=None) -> None:
    """Add repeat_penalty key variants for backend compatibility.

    If *val* is provided it is used directly; otherwise the value is read from cfg[key].
    All three common naming conventions are written via setdefault so existing entries
    (e.g. already loaded from a config file) take precedence.
    """
    if val is None:
        val = cfg.get(key)
    if val is not None:
        cfg.setdefault('repeat_penalty', val)
        cfg.setdefault('repetition_penalty', val)
        cfg.setdefault('repeatPenalty', val)
