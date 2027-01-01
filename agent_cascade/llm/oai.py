# Copyright 2023 The Qwen team, Alibaba Group. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import copy
import logging
import os
import threading
from pprint import pformat
from typing import Dict, Iterator, List, Optional

import httpx
import openai
import requests

from agent_cascade.utils.utils import format_as_text_message

if openai.__version__.startswith('0.'):
    from openai.error import OpenAIError  # noqa
else:
    from openai import OpenAIError

from agent_cascade.llm.base import ModelServiceError, _fire_usage_callback, register_llm
from agent_cascade.llm.function_calling import BaseFnCallModel
from agent_cascade.llm.schema import ASSISTANT, FunctionCall, Message
from agent_cascade.log import logger
from agent_cascade.utils.streaming import StreamStalledError

# Thread lock for protecting shared config state (api_base / api_key updates)
_config_lock = threading.Lock()

# Module-level cache for OpenAI clients to reuse TCP connections via httpx pool.
# Keyed by (base_url, api_key). Using an ordered dict as LRU: access moves to end,
# oldest entries are evicted when the cache exceeds _MAX_CACHE_SIZE.
_MAX_CACHE_SIZE = 16  # Max distinct (base_url, api_key) combos cached at once
_CLIENT_CACHE: Dict[tuple, openai.OpenAI] = {}
_CACHE_LOCK = threading.Lock()


def _get_cached_client(base_url: str, api_key: str) -> openai.OpenAI:
    """Get or create a cached OpenAI client for the given base_url and api_key.

    Uses LRU eviction: most recently accessed entry stays, oldest is evicted
    when cache exceeds _MAX_CACHE_SIZE to prevent unbounded memory growth.
    """
    key = (base_url, api_key)
    with _CACHE_LOCK:
        if key in _CLIENT_CACHE:
            # Move to end for LRU ordering (most recently used last)
            client = _CLIENT_CACHE.pop(key)
            _CLIENT_CACHE[key] = client
            # logger.debug(f"[CACHE] HIT key={key}")
            return client

        # Evict oldest entries if cache is full
        while len(_CLIENT_CACHE) >= _MAX_CACHE_SIZE:
            oldest_key, oldest_client = _CLIENT_CACHE.popitem(last=False)
            try:
                oldest_client.close()
            except Exception:
                pass

        # Create OpenAI client with httpx settings optimized for LM Studio.
        # keepalive_expiry defaults to 3.0s (below LM Studio's 5s server timeout)
        # so idle connections are proactively discarded before becoming stale.
        # Override via env var AGENT_CASCADE_LM_STUDIO_KEEPALIVE if needed per environment.
        from agent_cascade.settings import (HTTP_CONNECT_TIMEOUT, HTTP_POOL_TIMEOUT, HTTP_READ_TIMEOUT,
                                            HTTP_WRITE_TIMEOUT, LM_STUDIO_KEEPALIVE_SECONDS)
        keepalive = float(os.environ.get('AGENT_CASCADE_LM_STUDIO_KEEPALIVE', str(LM_STUDIO_KEEPALIVE_SECONDS)))
        logger.debug(f"[CACHE] MISS creating new client for {base_url}")
        _CLIENT_CACHE[key] = openai.OpenAI(
            base_url=base_url,
            api_key=api_key,
            http_client=httpx.Client(
                limits=httpx.Limits(keepalive_expiry=keepalive),
                timeout=httpx.Timeout(
                    read=HTTP_READ_TIMEOUT,
                    connect=HTTP_CONNECT_TIMEOUT,
                    write=HTTP_WRITE_TIMEOUT,
                    pool=HTTP_POOL_TIMEOUT,
                ),
            ),
        )
        return _CLIENT_CACHE[key]


def flush_client_cache() -> None:
    """Close all cached OpenAI clients and clear the cache. Called on shutdown."""
    with _CACHE_LOCK:
        for client in _CLIENT_CACHE.values():
            try:
                client.close()
            except Exception as e:
                logger.debug(f"Failed to close cached OAI client during flush: {e}")
        _CLIENT_CACHE.clear()


# Standard OpenAI-compatible inference parameters
ALLOWED_LLM_PARAMS = {
    # Per-instance prompt-cache routing key (BUG_0788); injected by _build_merged_cfg.
    'prompt_cache_key',
    'temperature',
    'top_p',
    'top_k',
    'n',
    'stop',
    'max_tokens',
    'presence_penalty',
    'frequency_penalty',
    'logit_bias',
    'user',
    'response_format',
    'tools',
    'tool_choice',
    'parallel_tool_calls',
    'min_p',
    'repeat_penalty',
    'repetition_penalty',
    'extra_body',
    'timeout',
    'request_timeout',
    'api_base',
    'api_key',
    # Standard OpenAI API param (o1/o3 reasoning models). Set per-endpoint via
    # the "Reasoning Effort" pulldown; backends that don't support it 400 → fatal.
    'reasoning_effort',
    # Streaming usage control — we inject this ourselves for our own backend to get
    # authoritative prompt-cache telemetry (see _should_send_include_usage). Never set
    # by callers; only added in _chat_stream when the target is a compatible backend.
    'stream_options'
}


def _should_send_include_usage(api_base: Optional[str]) -> bool:
    """Decide whether to request ``stream_options={"include_usage": True}`` on a stream.

    llama.cpp's llama-server (and our autoloader forwarder) emit a final usage chunk —
    including ``prompt_tokens_details.cached_tokens`` — only when this flag is set. We
    want it for cache telemetry, but must NEVER send unknown params to arbitrary
    third-party endpoints (some strict cloud proxies reject them).

    Gating policy (explicit + safe):
      - Env var ``AC_SEND_INCLUDE_USAGE`` wins: "1"/"true"/"yes" → on, "0"/"false"/"no" → off.
      - Otherwise default ON only when the base_url host is loopback (127.0.0.1 /
        localhost / ::1) — i.e. our local llama.cpp/autoloader. Anything else is left
        untouched so non-supporting backends keep working unchanged.

    Pure and total: any parse failure degrades to False (never send).
    """
    try:
        flag = os.environ.get('AC_SEND_INCLUDE_USAGE')
        if flag is not None:
            return flag.strip().lower() in ('1', 'true', 'yes', 'on')
        if not api_base:
            return False
        from urllib.parse import urlparse
        host = (urlparse(api_base).hostname or '').strip('[]').lower()
        return host in ('127.0.0.1', 'localhost', '::1')
    except Exception:
        return False


def _stream_error_payload(sse) -> Optional[dict]:
    """Return the provider error carried by an SSE frame, or ``None`` for normal chunks.

    BUG_0157: both llama.cpp/llama-server and our autoloader can answer HTTP 200
    (headers already flushed) and then abort a generation with an in-stream error
    event, e.g.::

        event: error
        data: {"error": {"message": "internal error generation | checkpoint ...",
                         "type": "server_error", "code": 500}}

    The OpenAI SDK parses that payload into a chunk *without* ``choices``, so the
    streaming loops yielded nothing and the caller saw a clean empty response —
    hiding the failure from every retry/cooldown layer. Detect the payload here so
    ``_raise_on_stream_error`` can surface it as a real exception.

    Accepts ``{"error": {...}}``, ``{"error": "text"}`` and any frame with
    ``event: error`` (falling back to the raw data as the message). Returns a
    normalized ``{'code': str|None, 'message': str}`` dict.
    """
    event = (getattr(sse, 'event', None) or '').strip().lower()
    data = getattr(sse, 'data', '') or ''
    if not data or data == '[DONE]':
        return None

    payload = None
    try:
        payload = sse.json()
    except Exception:
        payload = None

    error = payload.get('error') if isinstance(payload, dict) else None
    if error is None and event == 'error':
        # Error event without an ``error`` envelope (some servers put the text
        # directly in ``data`` or use ``{"message": ...}``).
        error = payload if isinstance(payload, dict) and payload.get('message') else {'message': data}
    if error is None:
        return None

    if isinstance(error, str):
        return {'code': None, 'message': error}
    if not isinstance(error, dict):
        return {'code': None, 'message': str(error)}

    code = error.get('code')
    if not (isinstance(code, int) or (isinstance(code, str) and code.strip().isdigit())):
        # Non-numeric app-level code (e.g. "server_error", "insufficient_quota"):
        # keep the numeric HTTP status if the payload carries one separately.
        code = error.get('status') or error.get('status_code')

    message = str(error.get('message') or error.get('detail') or error.get('type') or 'provider error')
    err_type = error.get('type')
    if err_type and str(err_type) not in message:
        message = f'{err_type}: {message}'

    code_str = str(code) if code is not None and str(code).strip() else None
    return {'code': code_str, 'message': message}


def _raise_on_stream_error(sse) -> None:
    """Raise :class:`ModelServiceError` when an SSE frame carries a provider error.

    BUG_0157: without this, a mid-generation HTTP 500/429 delivered as an SSE
    event is indistinguishable from a legitimately empty completion, so the
    engine retries it with no bound and no backoff (265 requests in 15 s).
    """
    err = _stream_error_payload(sse)
    if err is None:
        return
    status = err['code'] or '?'
    message = err['message']
    logger.error(f'Provider error mid-stream: HTTP {status} - {message}')
    raise ModelServiceError(code=err['code'], message=err['message'])


def _extract_reasoning_blocks(reasoning) -> Optional[List[dict]]:
    """Normalize a provider encrypted-reasoning payload into the structured list
    ``Message.reasoning_blocks`` expects: ``[{'id': str|None, 'encrypted_content': str}]``.

    The Chat Completions surface exposes a single ``reasoning`` object/dict carrying
    ``.id``/``.encrypted_content``; some gateways send a list of them. Accepts BOTH the
    SDK-object form (streaming chunks are cast to SDK objects that keep unknown fields
    as attributes) and the plain-dict form (non-stream / some proxies). Returns ``None``
    when nothing usable is present, so ``model_dump``'s forced ``exclude_none=True`` drops
    the key entirely — the strict "no echo" default. Distinct from plain-text
    ``reasoning_content``; never merged with it.
    """
    if reasoning is None:
        return None
    items = reasoning if isinstance(reasoning, list) else [reasoning]
    blocks = []
    for item in items:
        if isinstance(item, dict):
            enc = item.get('encrypted_content')
            rid = item.get('id')
        else:
            enc = getattr(item, 'encrypted_content', None)
            rid = getattr(item, 'id', None)
        if not enc:
            continue
        blocks.append({'id': rid, 'encrypted_content': enc})
    return blocks or None


def _extract_thought_signature(obj) -> Optional[str]:
    """Extract Gemini's opaque ``thought_signature`` from an assistant message or a
    tool_call object, or ``None`` when absent.

    Gemini thinking models return it at ``extra_content.google.thought_signature`` —
    per ``tool_calls[i]`` for functionCall turns (mandatory: replaying a prior tool-call
    without it returns HTTP 400) and at the message level for plain-text turns (recommended
    only). The ``openai`` SDK may surface ``extra_content`` as a typed attribute OR only in
    ``model_extra`` (a future/unknown field), and each nested level may arrive as a plain
    dict (non-stream / some proxies) or an SDK object (streaming chunks). Try every shape
    and return the verbatim string; return ``None`` when nothing usable is present so
    ``model_dump``'s forced ``exclude_none=True`` drops the key — the strict "no echo"
    default. Never synthesize or truncate: a corrupted signature returns 400.
    """
    if obj is None:
        return None

    def _pick(container, key):
        return container.get(key) if isinstance(container, dict) else getattr(container, key, None)

    # extra_content may be a typed attr, a plain-dict key (some proxies return raw dicts),
    # or land only in model_extra (R2 — SDK keeps unknown fields there).
    extra_content = _pick(obj, 'extra_content')
    if extra_content is None:
        model_extra = getattr(obj, 'model_extra', None)
        if isinstance(model_extra, dict):
            extra_content = model_extra.get('extra_content')
    if extra_content is None:
        return None
    google = _pick(extra_content, 'google')
    if google is None:
        return None
    sig = _pick(google, 'thought_signature')
    return sig if isinstance(sig, str) and sig else None


def _extract_usage(usage_obj):
    """Extract usage data from an OpenAI/DashScope usage object, including completion_tokens_details.

    Handles both OpenAI-style (completion_tokens_details) and DashScope-style
    (output_tokens_details with reason_tokens/thought_tokens) attribute names.
    Returns empty dict if usage_obj is None/empty.
    """
    if not usage_obj:
        return {}
    usage_dict = {}

    # Basic token counts — support both OpenAI and DashScope naming
    if hasattr(usage_obj, 'prompt_tokens') and usage_obj.prompt_tokens is not None:
        usage_dict['prompt_tokens'] = usage_obj.prompt_tokens
    elif hasattr(usage_obj, 'input_tokens') and usage_obj.input_tokens is not None:
        usage_dict['prompt_tokens'] = usage_obj.input_tokens

    if hasattr(usage_obj, 'completion_tokens') and usage_obj.completion_tokens is not None:
        usage_dict['completion_tokens'] = usage_obj.completion_tokens
    elif hasattr(usage_obj, 'output_tokens') and usage_obj.output_tokens is not None:
        usage_dict['completion_tokens'] = usage_obj.output_tokens

    if hasattr(usage_obj, 'total_tokens') and usage_obj.total_tokens is not None:
        usage_dict['total_tokens'] = usage_obj.total_tokens

    # Capture completion_tokens_details (OpenAI naming)
    details_obj = None
    if hasattr(usage_obj, 'completion_tokens_details') and usage_obj.completion_tokens_details:
        details_obj = usage_obj.completion_tokens_details
    elif hasattr(usage_obj, 'output_tokens_details') and usage_obj.output_tokens_details:
        # DashScope naming for output token breakdown
        details_obj = usage_obj.output_tokens_details

    if details_obj is not None:
        details = {}
        # Extract reasoning tokens (OpenAI or DashScope naming)
        if hasattr(details_obj, 'reasoning_tokens') and details_obj.reasoning_tokens is not None:
            details['reasoning_tokens'] = details_obj.reasoning_tokens
        elif hasattr(details_obj, 'reason_tokens') and details_obj.reason_tokens is not None:
            details['reasoning_tokens'] = details_obj.reason_tokens

        # Add thought tokens to reasoning (DashScope specific)
        if hasattr(details_obj, 'thought_tokens') and details_obj.thought_tokens is not None:
            current_reasoning = details.get('reasoning_tokens', 0) or 0
            details['reasoning_tokens'] = current_reasoning + details_obj.thought_tokens

        # Other token details (safe extraction with None checks)
        if hasattr(details_obj, 'tool_calls_tokens') and details_obj.tool_calls_tokens is not None:
            details['tool_calls_tokens'] = details_obj.tool_calls_tokens
        if hasattr(details_obj, 'accepted_prediction_tokens') and details_obj.accepted_prediction_tokens is not None:
            details['accepted_prediction_tokens'] = details_obj.accepted_prediction_tokens
        if hasattr(details_obj, 'audio_tokens') and details_obj.audio_tokens is not None:
            details['audio_tokens'] = details_obj.audio_tokens

        if details:
            usage_dict['completion_tokens_details'] = details

    # Capture prompt_tokens_details (caching info from newer OpenAI APIs)
    pdetails_obj = None
    if hasattr(usage_obj, 'prompt_tokens_details') and usage_obj.prompt_tokens_details:
        pdetails_obj = usage_obj.prompt_tokens_details
    elif hasattr(usage_obj, 'input_tokens_details') and usage_obj.input_tokens_details:
        pdetails_obj = usage_obj.input_tokens_details

    if pdetails_obj is not None:
        pdetails = {}
        if hasattr(pdetails_obj, 'cached_tokens') and pdetails_obj.cached_tokens is not None:
            pdetails['cached_tokens'] = pdetails_obj.cached_tokens
        if hasattr(pdetails_obj, 'audio_tokens') and pdetails_obj.audio_tokens is not None:
            pdetails['audio_tokens'] = pdetails_obj.audio_tokens
        if pdetails:
            usage_dict['prompt_tokens_details'] = pdetails

    return usage_dict


# ── Circuit-breaker consult for bypass HTTP paths (Change E) ─────────────────
# The router's per-server breaker gates call_with_fallback; paths that fire HTTP
# directly (context detection) must consult it too or they hammer a busy server.


def _breaker_blocks_base(api_base: Optional[str]) -> bool:
    """True when a live router's server breaker says this base must not be contacted.

    Consults the weakref registry in ``api_router_pkg.breaker_gate`` (registered by
    APIRouter.__init__). Non-mutating: never transitions breaker state or claims the
    half-open probe slot — those are reserved for real call_with_fallback traffic.
    Fails open (returns False) if no router is registered or on any internal error.
    """
    if not api_base:
        return False
    try:
        from agent_cascade.api_router_pkg.breaker_gate import should_skip
        return should_skip(api_base)
    except Exception:
        pass  # never let the breaker check break normal operation
    return False


@register_llm('oai')
class TextChatAtOAI(BaseFnCallModel):

    @property
    def support_log_api_post(self) -> bool:
        # This backend implements the raw-POST dump (see chat()/raw_chat()).
        return True

    @property
    def support_prompt_cache_key(self) -> bool:
        # OpenAI-compatible request field; passed through ALLOWED_LLM_PARAMS to the SDK.
        return True

    def __init__(self, cfg: Optional[Dict] = None):
        super().__init__(cfg)
        self.model = self.model or 'local-model'
        cfg = cfg or {}

        api_base = cfg.get('api_base')
        api_base = api_base or cfg.get('base_url')
        api_base = api_base or cfg.get('model_server')
        api_base = (api_base or '').strip()

        api_key = cfg.get('api_key')
        api_key = api_key or os.getenv('OPENAI_API_KEY')
        api_key = (api_key or 'EMPTY').strip()

        self.api_base = api_base
        self.api_key = api_key

        if openai.__version__.startswith('0.'):
            if api_base:
                openai.api_base = api_base
            if api_key:
                openai.api_key = api_key
            self._complete_create = openai.Completion.create
            self._chat_complete_create = openai.ChatCompletion.create
        else:
            api_kwargs = {}
            if api_base:
                api_kwargs['base_url'] = api_base
            if api_key:
                api_kwargs['api_key'] = api_key

            def _chat_complete_create(*args, **kwargs):
                # OpenAI API v1 does not allow the following args, must pass by extra_body
                extra_params = ['top_k', 'repetition_penalty', 'repeat_penalty', 'repeatPenalty', 'min_p']
                if any((k in kwargs) for k in extra_params):
                    kwargs['extra_body'] = copy.deepcopy(kwargs.get('extra_body', {}))
                    for k in extra_params:
                        if k in kwargs:
                            kwargs['extra_body'][k] = kwargs.pop(k)
                if 'request_timeout' in kwargs:
                    kwargs['timeout'] = kwargs.pop('request_timeout')

                local_api_kwargs = dict(api_kwargs)
                if 'api_base' in kwargs:
                    local_api_kwargs['base_url'] = kwargs.pop('api_base')
                if 'api_key' in kwargs:
                    local_api_kwargs['api_key'] = kwargs.pop('api_key')

                # Get cached client (reuses TCP connections via httpx pool)
                client = _get_cached_client(
                    base_url=local_api_kwargs.get('base_url'),
                    api_key=local_api_kwargs.get('api_key'),
                )

                return client.chat.completions.create(*args, **kwargs)

            def _complete_create(*args, **kwargs):
                # OpenAI API v1 does not allow the following args, must pass by extra_body
                extra_params = ['top_k', 'repetition_penalty', 'repeat_penalty', 'repeatPenalty', 'min_p']
                if any((k in kwargs) for k in extra_params):
                    kwargs['extra_body'] = copy.deepcopy(kwargs.get('extra_body', {}))
                    for k in extra_params:
                        if k in kwargs:
                            kwargs['extra_body'][k] = kwargs.pop(k)
                if 'request_timeout' in kwargs:
                    kwargs['timeout'] = kwargs.pop('request_timeout')

                local_api_kwargs = dict(api_kwargs)
                if 'api_base' in kwargs:
                    local_api_kwargs['base_url'] = kwargs.pop('api_base')
                if 'api_key' in kwargs:
                    local_api_kwargs['api_key'] = kwargs.pop('api_key')

                client = _get_cached_client(
                    base_url=local_api_kwargs.get('base_url'),
                    api_key=local_api_kwargs.get('api_key'),
                )
                return client.completions.create(*args, **kwargs)

            self._complete_create = _complete_create
            self._chat_complete_create = _chat_complete_create

        # Attempt to dynamically detect context window size from local model servers (LM Studio, Ollama, etc.)
        self.dynamic_model = not cfg.get('model') or cfg.get('model') == 'whatever_is_on'
        self.original_model = self.model
        # The model id the server actually reports in its responses (e.g. a llama.cpp
        # --alias / gguf filename). Tracked SEPARATELY from self.model: self.model is
        # kept as the user's configured name (the canonical identity for telemetry and
        # A/B fingerprinting), while _server_model feeds context-window detection, which
        # needs to match the id the server exposes in /models.
        self._server_model = None

        # Capability flag for echoing provider encrypted-reasoning blobs (OpenAI o-series /
        # GPT-5.x, OpenRouter pass-through, xAI Grok). DEFAULT OFF → strict no-op: existing
        # endpoints never emit the provider 'reasoning' echo key. Opt in per-endpoint via the
        # config key 'supports_encrypted_reasoning' (top-level cfg or generate_cfg). NOT inferred
        # from model name — explicit opt-in only.
        self.supports_encrypted_reasoning = bool(
            self.cfg.get('supports_encrypted_reasoning')
            or self.generate_cfg.get('supports_encrypted_reasoning'))

        # Capability flag for echoing Gemini thought_signature on tool-call parts. DEFAULT OFF →
        # strict no-op: non-Gemini endpoints never emit the 'extra_content' echo key. Gemini
        # thinking models (gemini-4-hydrogen etc.) attach an opaque thought_signature to each
        # functionCall part and return HTTP 400 if a prior tool-call is replayed without it. Opt
        # in per-endpoint via the config key 'supports_thought_signature' (top-level cfg or
        # generate_cfg). NOT inferred from model name — explicit opt-in only. See BUG_0543.
        self.supports_thought_signature = bool(
            self.cfg.get('supports_thought_signature')
            or self.generate_cfg.get('supports_thought_signature'))

        if api_base and self.model and 'max_input_tokens' not in self.generate_cfg:
            self._detect_context_window(api_base, api_key)

    def _detect_context_window(self, api_base: str, api_key: str):
        # ── Change E gate: context length is non-critical. If the router's server breaker
        # forbids contacting this base (busy loading a model), skip THIS detection cycle
        # entirely — zero /models GETs. The next call after the window elapses will retry.
        if _breaker_blocks_base(api_base):
            logger.debug(f"[oai] Skipping context-window detection for {api_base} "
                         f"(server breaker open — server busy loading a model).")
            return
        try:
            models_url = f"{api_base.rstrip('/')}/models"
            headers = {'Authorization': f"Bearer {api_key}"} if api_key != 'EMPTY' else {}
            response = requests.get(models_url, headers=headers, timeout=5)
            if response.status_code == 200:
                models_data = response.json()
                data = models_data.get('data', [])
                non_chat_keywords = ['whisper', 'tts-', '-tts', 'embedding', 'rerank']
                target_model = None

                # Ids to match against: the user's configured name plus the id the server
                # last reported in its responses. Matching both preserves exact-match
                # behavior (the server id can differ from the config alias, e.g. a gguf
                # filename) without mutating self.model. Shared by the exact and substring
                # passes below so they cannot drift.
                _match_ids = {self.model}
                if self._server_model:
                    _match_ids.add(self._server_model)

                # 1. Try exact match (config name or server-reported id)
                for m in data:
                    if m.get('id') in _match_ids:
                        target_model = m
                        break

                # 2. Prefer models marked as "loaded" by the server (llama-autoloader compatibility)
                if not target_model:
                    loaded_models = [m for m in data if m.get('loaded') is True]
                    if len(loaded_models) == 1:
                        target_model = loaded_models[0]
                        logger.debug(f"Using loaded model '{target_model.get('id')}' for context detection.")
                    elif len(loaded_models) > 1:
                        # Multiple loaded — try substring match against the same id set
                        # used by the exact pass above (config name and/or server-reported id).
                        for m in loaded_models:
                            mid_lower = m.get('id', '').lower()
                            if any(n.lower() in mid_lower for n in _match_ids):
                                target_model = m
                                logger.debug(
                                    f"Using loaded model '{target_model.get('id')}' for context detection (name match)."
                                )
                                break

                # 3. If no exact match and only one model, assume it's the one
                # BUT ONLY if it's a plausible chat model and we are in dynamic mode.
                if not target_model and len(data) == 1:
                    m_id = data[0].get('id', '').lower()
                    # Skip auto-selection for models that are clearly for other tasks (TTS, Whisper, etc.)
                    is_plausible_chat = not any(k in m_id for k in non_chat_keywords)

                    if is_plausible_chat:
                        if self.dynamic_model:
                            target_model = data[0]
                            new_model_id = target_model.get('id')
                            logger.info(
                                f"Auto-selected single available model '{new_model_id}' for calls and context detection."
                            )
                            self.model = new_model_id
                            self.original_model = new_model_id
                        else:
                            # User provided a model name, but it wasn't in the list.
                            # We can use the single available model for CONTEXT detection, but we keep the user's name for calls.
                            target_model = data[0]
                            logger.info(
                                f"Using single available model '{target_model.get('id')}' for context length detection fallback."
                            )

                # 4. Special case for LM Studio / whatever_is_on
                if not target_model and (self.model == 'whatever_is_on' or not data):
                    # Use the first model if it exists and looks plausible
                    if data:
                        m_id = data[0].get('id', '').lower()
                        if not any(k in m_id for k in non_chat_keywords):
                            target_model = data[0]
                            logger.info(
                                f"Picking first available model '{target_model.get('id')}' for potential context detection."
                            )

                if target_model:
                    # 5. Extract context length from model object (check direct and nested config)
                    ctx_len = (target_model.get('context_length') or target_model.get('max_context_length') or
                               target_model.get('config', {}).get('context_length') or
                               target_model.get('config', {}).get('max_context_length'))

                    # 6. If still missing, try querying the specific model endpoint
                    if not ctx_len:
                        try:
                            specific_url = f"{models_url}/{target_model.get('id')}"
                            logger.debug(f"Missing context metadata in list. Trying specific endpoint: {specific_url}")
                            spec_resp = requests.get(specific_url, headers=headers, timeout=3)
                            if spec_resp.status_code == 200:
                                spec_data = spec_resp.json()
                                ctx_len = (spec_data.get('context_length') or spec_data.get('max_context_length') or
                                           spec_data.get('config', {}).get('context_length') or
                                           spec_data.get('config', {}).get('max_context_length'))
                        except Exception as inner_e:
                            logger.debug(f"Individual model metadata query failed: {inner_e}")

                    if ctx_len:
                        detected_len = int(ctx_len)
                        # Only auto-update if not manually set by user, or if we are upgrading from a default/small value
                        current_val = self.generate_cfg.get('max_input_tokens')
                        if not current_val or current_val == 58000 or current_val == 4096:
                            logger.info(
                                f"Dynamically detected context window for {target_model.get('id')}: {detected_len}")
                            self.generate_cfg['max_input_tokens'] = detected_len
                        else:
                            logger.debug(
                                f"Detected context window {detected_len} for {target_model.get('id')}, but keeping user-defined limit of {current_val}."
                            )
                    else:
                        logger.info(
                            f"Model {target_model.get('id')} found, but could not detect context length via API.")
                else:
                    logger.debug(f"Could not identify a target model in {models_url} for context length detection.")
        except Exception as e:
            logger.debug(f"Optional context length detection failed: {e}")

    def _chat_stream(
        self,
        messages: List[Message],
        delta_stream: bool,
        generate_cfg: dict,
    ) -> Iterator[List[Message]]:
        messages = self.convert_messages_to_dicts(messages, generate_cfg=generate_cfg)
        # logger.debug(f'LLM Input generate_cfg: \n{generate_cfg}')
        local_model = generate_cfg.pop('model', None)
        if local_model is None:
            local_model = self.original_model if self.dynamic_model else self.model
        request_model = local_model
        # if self.dynamic_model:
        #     logger.debug(f"LLM model selection: self.model={self.model!r}, original_model={self.original_model!r}, local_model={local_model!r}, request_model={request_model!r}")

        # PROBE (gated on STREAM_BACKEND_DEBUG): per-stream token so concurrent
        # streams on the SAME model don't interleave/corrupt chunk-cadence state.
        import uuid as _uuid_probe
        _probe_stream_id = _uuid_probe.uuid4().hex[:8]

        log_api_post = generate_cfg.pop('log_api_post', False)

        # Update local infrastructure state if changed in UI
        new_base = generate_cfg.get('api_base')
        new_key = generate_cfg.get('api_key')
        config_changed = False
        with _config_lock:
            if (new_base and new_base != self.api_base) or (new_key and new_key != self.api_key):
                # Don't evict the old client — it may still be in use by in-flight requests.
                # The new config will create a new cache entry; LRU eviction handles cleanup.
                self.api_base = new_base or self.api_base
                self.api_key = new_key or self.api_key
                config_changed = True
            cur_base = self.api_base
            cur_key = self.api_key
        if config_changed:
            logger.info(f"LLM infrastructure changed. Re-detecting context for: {cur_base}")
            self._detect_context_window(cur_base, cur_key)

        # Strict Allowlist: Only pass parameters that the LLM API actually understands
        generate_cfg = {k: v for k, v in generate_cfg.items() if k in ALLOWED_LLM_PARAMS}

        # Request authoritative usage (incl. prompt_tokens_details.cached_tokens) so
        # telemetry can classify prompt-cache hit/miss exactly instead of guessing from
        # TTFB. Gated to our own backend only — never sent to third-party endpoints.
        try:
            if _should_send_include_usage(cur_base):
                generate_cfg['stream_options'] = {'include_usage': True}
        except Exception as e:
            logger.debug('Failed to set stream_options include_usage: %s', e)

        if log_api_post:
            try:
                import json
                import time
                from pathlib import Path

                from agent_cascade.settings import DEFAULT_WORKSPACE
                debug_dir = Path(DEFAULT_WORKSPACE) / 'logs' / 'debug'
                debug_dir.mkdir(parents=True, exist_ok=True)
                dump_file = debug_dir / f"api_post_{int(time.time()*1000)}.json"
                dump_data = {'model': request_model, 'messages': messages, **generate_cfg}
                with open(dump_file, 'w', encoding='utf-8') as f:
                    json.dump(dump_data, f, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.error(f"Failed to dump API POST: {e}")

        response = None
        try:
            #logger.debug(f"[TOOL_RECOVERY] _chat_stream _chat_complete_create START model={request_model}")
            response = self._chat_complete_create(model=request_model, messages=messages, stream=True, **generate_cfg)
            #logger.debug(f"[TOOL_RECOVERY] _chat_stream _chat_complete_create END (got response iterator)")

            from agent_cascade.settings import STREAM_MAX_SILENCE_SECONDS, STREAM_MAX_TOTAL_SECONDS
            from agent_cascade.utils.streaming import watch_stream

            if delta_stream:
                # Use _iter_events() to fully drain SSE stream so connection is returned to pool
                for sse in watch_stream(
                        response._iter_events(),
                        STREAM_MAX_SILENCE_SECONDS,
                        STREAM_MAX_TOTAL_SECONDS,
                        error_message_prefix='OpenAI',
                ):
                    if sse.data == '[DONE]':
                        continue
                    # BUG_0157: surface mid-generation provider errors (SSE error frames)
                    # instead of letting them look like a clean empty completion.
                    _raise_on_stream_error(sse)
                    raw_chunk = sse.json()
                    chunk = response._client._process_response_data(data=raw_chunk,
                                                                    cast_to=response._cast_to,
                                                                    response=response.response)

                    # Capture the model id the server reports (e.g. a llama.cpp --alias /
                    # gguf filename). Stored in _server_model ONLY — self.model stays as the
                    # user's configured name so telemetry/A-B fingerprinting keep a single
                    # canonical identity. A change in the reported id re-triggers context
                    # detection (same condition as before, without mutating self.model).
                    if hasattr(chunk, 'model') and chunk.model:
                        if chunk.model != self._server_model:
                            self._server_model = chunk.model
                            if self.dynamic_model and cur_base:
                                self._detect_context_window(cur_base, cur_key)

                    if chunk.choices:
                        reasoning = chunk.choices[0].delta.reasoning_content if hasattr(
                            chunk.choices[0].delta, 'reasoning_content') else ''
                        content = chunk.choices[0].delta.content if hasattr(chunk.choices[0].delta, 'content') else ''
                        if reasoning or content:
                            yield [Message(role=ASSISTANT, content=content or '', reasoning_content=reasoning or '')]
            else:
                full_response = ''
                full_reasoning_content = ''
                # Encrypted-reasoning blobs arrive out-of-band from text deltas (the completed
                # reasoning item is emitted as its own chunk). Accumulate separately.
                full_reasoning_blocks = None
                # Gemini message-level thought_signature (non-FC turns; recommended, optional).
                # Accumulate separately from per-tool-call signatures (those ride on the
                # full_tool_calls entries directly). See BUG_0543.
                full_thought_signature = None
                full_tool_calls = []
                last_usage = None  # Track most recent usage; may arrive in a chunk without choices
                _usage_emitted = False
                # Use _iter_events() to fully drain SSE stream so connection is returned to pool
                for sse in watch_stream(
                        response._iter_events(),
                        STREAM_MAX_SILENCE_SECONDS,
                        STREAM_MAX_TOTAL_SECONDS,
                        error_message_prefix='OpenAI',
                ):
                    if sse.data == '[DONE]':
                        continue
                    # BUG_0157: surface mid-generation provider errors (SSE error frames)
                    # instead of letting them look like a clean empty completion.
                    _raise_on_stream_error(sse)
                    raw_chunk = sse.json()
                    chunk = response._client._process_response_data(data=raw_chunk,
                                                                    cast_to=response._cast_to,
                                                                    response=response.response)

                    # ── PROBE (gated on STREAM_BACKEND_DEBUG): LLM SSE chunk cadence ──
                    # Records when each real chunk arrives so we can distinguish
                    # "LLM not streaming incrementally" (one burst at the end) from
                    # "streaming fine but broadcast delayed". No-op when disabled.
                    try:
                        from agent_cascade.api_integration_pkg.streaming import _probe_llm_chunk
                        _probe_llm_chunk(_probe_stream_id, request_model)
                    except Exception:
                        pass

                    # Capture the model id the server reports (see _server_model note above).
                    # Stored in _server_model only — self.model keeps the configured name.
                    if hasattr(chunk, 'model') and chunk.model:
                        if chunk.model != self._server_model:
                            self._server_model = chunk.model
                            if self.dynamic_model and cur_base:
                                self._detect_context_window(cur_base, cur_key)

                    # Capture this chunk's usage BEFORE processing choices so it's available immediately
                    _chunk_usage = None
                    if hasattr(chunk, 'usage') and chunk.usage:
                        _chunk_usage = _extract_usage(chunk.usage)
                        last_usage = _chunk_usage

                        # Fire usage callback with ground-truth data from API (set by base.py chat())
                        _fire_usage_callback(_chunk_usage)

                    if chunk.choices:
                        if hasattr(chunk.choices[0].delta,
                                   'reasoning_content') and chunk.choices[0].delta.reasoning_content:
                            full_reasoning_content += chunk.choices[0].delta.reasoning_content
                        if hasattr(chunk.choices[0].delta, 'content') and chunk.choices[0].delta.content:
                            full_response += chunk.choices[0].delta.content
                        # Encrypted-reasoning blob: the completed reasoning item arrives on its own
                        # chunk's delta.reasoning (not as text deltas). Extract + accumulate.
                        new_blocks = _extract_reasoning_blocks(getattr(chunk.choices[0].delta, 'reasoning', None))
                        if new_blocks:
                            full_reasoning_blocks = full_reasoning_blocks or []
                            full_reasoning_blocks.extend(new_blocks)
                        # Message-level thought_signature (non-FC turn): may arrive on a delta with
                        # empty content. Keep the FIRST non-empty one verbatim (sig is constant per
                        # turn), guarded by `is None` below so later deltas don't re-read it.
                        if full_thought_signature is None:
                            _delta_sig = _extract_thought_signature(chunk.choices[0].delta)
                            if _delta_sig:
                                full_thought_signature = _delta_sig
                        if hasattr(chunk.choices[0].delta, 'tool_calls') and chunk.choices[0].delta.tool_calls:
                            # Track which positions were matched in this chunk to handle parallel tool calls sharing same index
                            _chunk_matched = set()
                            _initial_len = len(
                                full_tool_calls)  # Prevent merging distinct new calls created within this chunk
                            for tc in chunk.choices[0].delta.tool_calls:
                                tc_id = getattr(tc, 'id', None)
                                tc_func = getattr(tc, 'function', None)
                                tc_name = getattr(tc_func, 'name', None) or '' if tc_func else ''
                                tc_args = getattr(tc_func, 'arguments', None) or '' if tc_func else ''
                                # Per-tool-call thought_signature may arrive on ANY delta for this
                                # index — including a continuation delta with empty name/args (R3).
                                tc_sig = _extract_thought_signature(tc)

                                # Find existing tool call to append to (by ID, then reverse fallback for Grok compat)
                                matched = None
                                matched_idx = -1
                                if tc_id and full_tool_calls:
                                    # Has an ID — match by function_id across all entries
                                    for idx, existing in enumerate(full_tool_calls):
                                        if existing.extra.get('function_id') == tc_id and idx not in _chunk_matched:
                                            matched = existing
                                            matched_idx = idx
                                            break
                                elif full_tool_calls:
                                    # No ID — reverse walk to match most recent entry first.
                                    # Grok sends parallel tool calls with same index=0; continuations arrive
                                    # for the newest call before older ones finish, so we need last-first matching.
                                    # NAME-AWARE (Bug B): a delta with a NON-EMPTY tc_name only matches an
                                    # entry with the SAME name (a continuation of that call); an empty tc_name
                                    # is a bare-args continuation and matches the most recent entry. A fresh
                                    # non-empty name that differs from every existing entry must NOT match —
                                    # it starts a NEW parallel call, so leave matched=None to append below.
                                    for idx in range(len(full_tool_calls) - 1, -1, -1):
                                        if idx not in _chunk_matched and idx < _initial_len:
                                            if tc_name:
                                                existing_name = (full_tool_calls[idx].function_call.name or '')
                                                if existing_name == tc_name:
                                                    matched = full_tool_calls[idx]
                                                    matched_idx = idx
                                                    break
                                            else:
                                                matched = full_tool_calls[idx]
                                                matched_idx = idx
                                                break
                                    # All pre-existing entries matched this chunk: merge into the last
                                    # entry ONLY for a true continuation (empty tc_name, non-empty
                                    # tc_args). A NON-EMPTY tc_name means a fresh call — leave matched=None
                                    # so a new entry is appended instead of fusing two distinct parallel
                                    # calls (Bug B).
                                    if matched is None and _initial_len > 0 and not tc_name and tc_args:
                                        matched = full_tool_calls[-1]
                                        matched_idx = len(full_tool_calls) - 1

                                # Mark the matched position so next tool call in this chunk won't reuse it
                                if matched is not None:
                                    _chunk_matched.add(matched_idx)

                                if matched:
                                    if tc_name:
                                        matched.function_call.name = (matched.function_call.name or '') + tc_name
                                    if tc_args:
                                        matched.function_call.arguments = (matched.function_call.arguments or
                                                                           '') + tc_args
                                    # Signature may arrive on a later continuation delta for the
                                    # same index — attach when present (never overwrite with None).
                                    if tc_sig:
                                        matched.thought_signature = tc_sig
                                else:
                                    new_idx = len(full_tool_calls)
                                    full_tool_calls.append(
                                        Message(role=ASSISTANT,
                                                content='',
                                                function_call=FunctionCall(name=tc_name, arguments=tc_args),
                                                thought_signature=tc_sig,
                                                extra={'function_id': tc_id or f'call_{new_idx}'}))
                                    # Mark the newly created entry so subsequent deltas in this chunk
                                    # won't merge into it (parallel tool calls should stay separate)
                                    _chunk_matched.add(new_idx)

                        res = []
                        finish_reason = getattr(chunk.choices[0], 'finish_reason', None)
                        extra = {}
                        if finish_reason:
                            extra['finish_reason'] = finish_reason
                        # Prefer current chunk's usage; fall back to last seen usage from prior chunks
                        usage_to_attach = _chunk_usage or last_usage
                        if usage_to_attach:
                            extra['usage'] = usage_to_attach
                            _usage_emitted = True

                        if full_reasoning_content or full_response or full_reasoning_blocks:
                            res.append(
                                Message(role=ASSISTANT,
                                        content=full_response,
                                        reasoning_content=full_reasoning_content,
                                        reasoning_blocks=full_reasoning_blocks,
                                        thought_signature=full_thought_signature,
                                        extra=extra))
                        if full_tool_calls:
                            for tc in full_tool_calls:
                                if not tc.extra:
                                    tc.extra = {}
                                tc.extra.update(extra)
                            res += full_tool_calls
                        yield res

                # ── PROBE (gated on STREAM_BACKEND_DEBUG): flush LLM chunk-cadence summary ──
                try:
                    from agent_cascade.api_integration_pkg.streaming import _probe_llm_flush
                    _probe_llm_flush(_probe_stream_id, request_model)
                except Exception:
                    pass

                # If usage arrived after the last choices chunk (usage-only final chunk),
                # emit it now so telemetry can pick it up
                if last_usage and not _usage_emitted and (full_response or full_reasoning_content or full_tool_calls or full_reasoning_blocks):
                    # Fire callback for late-arriving usage data
                    _fire_usage_callback(last_usage)

                    extra = {'usage': last_usage}
                    res = []
                    if full_reasoning_content or full_response or full_reasoning_blocks:
                        res.append(
                            Message(role=ASSISTANT,
                                    content=full_response,
                                    reasoning_content=full_reasoning_content,
                                    reasoning_blocks=full_reasoning_blocks,
                                    thought_signature=full_thought_signature,
                                    extra=extra))
                    if full_tool_calls:
                        for tc in full_tool_calls:
                            if not tc.extra:
                                tc.extra = {}
                            tc.extra.update(extra)
                        res += full_tool_calls
                    yield res
        except OpenAIError as ex:
            code = str(getattr(ex, 'code', None) or getattr(ex, 'status_code', None) or '')
            raise ModelServiceError(exception=ex, code=code if code else None)
        except StreamStalledError as ex:
            # Catch ONLY the watchdog timeout (BUG_0028); unrelated RuntimeErrors
            # propagate with their natural type instead of a generic retryable wrap.
            raise ModelServiceError(exception=ex)
        except (httpx.ReadError, httpx.ConnectError, httpx.TimeoutException, ConnectionResetError, OSError) as ex:
            # Catch non-OpenAI network/transport errors so they are wrapped
            # as ModelServiceError and caught by Layer 1 retry logic
            code = None
            if hasattr(ex, 'response') and ex.response is not None:
                code = str(getattr(ex.response, 'status_code', None) or '')
            raise ModelServiceError(exception=ex, code=code if code else None)
        finally:
            # Close response to return connection to the httpx pool for reuse
            if response is not None:
                response.close()

    def _chat_no_stream(
        self,
        messages: List[Message],
        generate_cfg: dict,
    ) -> List[Message]:
        messages = self.convert_messages_to_dicts(messages, generate_cfg=generate_cfg)
        local_model = generate_cfg.pop('model', None)
        if local_model is None:
            local_model = self.original_model if self.dynamic_model else self.model
        request_model = local_model
        if self.dynamic_model:
            logger.debug(
                f"LLM model selection: self.model={self.model!r}, original_model={self.original_model!r}, local_model={local_model!r}, request_model={request_model!r}"
            )

        log_api_post = generate_cfg.pop('log_api_post', False)

        # Update local infrastructure state if changed in UI
        new_base = generate_cfg.get('api_base')
        new_key = generate_cfg.get('api_key')
        config_changed = False
        with _config_lock:
            if (new_base and new_base != self.api_base) or (new_key and new_key != self.api_key):
                # Don't evict the old client — it may still be in use by in-flight requests.
                # The new config will create a new cache entry; LRU eviction handles cleanup.
                self.api_base = new_base or self.api_base
                self.api_key = new_key or self.api_key
                config_changed = True
            cur_base = self.api_base
            cur_key = self.api_key
        if config_changed:
            logger.info(f"LLM infrastructure changed. Re-detecting context for: {cur_base}")
            self._detect_context_window(cur_base, cur_key)

        # Strict Allowlist: Only pass parameters that the LLM API actually understands
        generate_cfg = {k: v for k, v in generate_cfg.items() if k in ALLOWED_LLM_PARAMS}

        if log_api_post:
            try:
                import json
                import time
                from pathlib import Path

                from agent_cascade.settings import DEFAULT_WORKSPACE
                debug_dir = Path(DEFAULT_WORKSPACE) / 'logs' / 'debug'
                debug_dir.mkdir(parents=True, exist_ok=True)
                dump_file = debug_dir / f"api_post_{int(time.time()*1000)}.json"
                dump_data = {'model': request_model, 'messages': messages, **generate_cfg}
                with open(dump_file, 'w', encoding='utf-8') as f:
                    json.dump(dump_data, f, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.error(f"Failed to dump API POST: {e}")

        response = None
        try:
            response = self._chat_complete_create(model=request_model, messages=messages, stream=False, **generate_cfg)

            # Capture the model id the server reports (see _server_model note above).
            # Stored in _server_model only — self.model keeps the configured name.
            if hasattr(response, 'model') and response.model:
                if response.model != self._server_model:
                    self._server_model = response.model
                    if self.dynamic_model and cur_base:
                        self._detect_context_window(cur_base, cur_key)

            finish_reason = getattr(response.choices[0], 'finish_reason', None)
            extra = {'finish_reason': finish_reason} if finish_reason else {}

            # Feature 006: Capture usage info from OpenAI non-streaming response
            if hasattr(response, 'usage') and response.usage:
                extra['usage'] = _extract_usage(response.usage)

                # Fire callback for non-streaming usage data
                _fire_usage_callback(extra['usage'])

            msg = response.choices[0].message
            result = []

            # Provider encrypted-reasoning blob (opaque; distinct from plain-text reasoning_content).
            # Attached only to the content/reasoning-bearing message — never to per-tool-call messages.
            reasoning_blocks = _extract_reasoning_blocks(getattr(msg, 'reasoning', None))

            # Handle tool_calls (native function calling mode)
            if hasattr(msg, 'tool_calls') and msg.tool_calls:
                for tc in msg.tool_calls:
                    tc_id = getattr(tc, 'id', None) or f'call_{len(result)}'
                    tc_func = getattr(tc, 'function', None)
                    tc_name = getattr(tc_func, 'name', '') if tc_func else ''
                    tc_args = getattr(tc_func, 'arguments', '') if tc_func else ''
                    result.append(
                        Message(role=ASSISTANT,
                                content='',
                                function_call=FunctionCall(name=tc_name, arguments=tc_args),
                                thought_signature=_extract_thought_signature(tc),
                                extra={'function_id': tc_id}))
                # Also include content/reasoning if present alongside tool_calls
                reasoning = getattr(msg, 'reasoning_content', None) or ''
                content = msg.content or ''
                if content or reasoning or reasoning_blocks:
                    result.insert(0,
                                  Message(role=ASSISTANT,
                                          content=content,
                                          reasoning_content=reasoning,
                                          reasoning_blocks=reasoning_blocks,
                                          thought_signature=_extract_thought_signature(msg),
                                          extra=extra))
            else:
                # No tool_calls — standard text response
                reasoning = getattr(msg, 'reasoning_content', None) or ''
                result.append(
                    Message(role=ASSISTANT,
                            content=msg.content or '',
                            reasoning_content=reasoning,
                            reasoning_blocks=reasoning_blocks,
                            thought_signature=_extract_thought_signature(msg),
                            extra=extra))
            return result
        except OpenAIError as ex:
            code = str(getattr(ex, 'code', None) or getattr(ex, 'status_code', None) or '')
            raise ModelServiceError(exception=ex, code=code if code else None)
        except (httpx.ReadError, httpx.ConnectError, httpx.TimeoutException, ConnectionResetError, OSError) as ex:
            # Catch non-OpenAI network/transport errors so they are wrapped
            # as ModelServiceError and caught by Layer 1 retry logic
            code = None
            if hasattr(ex, 'response') and ex.response is not None:
                code = str(getattr(ex.response, 'status_code', None) or '')
            raise ModelServiceError(exception=ex, code=code if code else None)
        finally:
            # Non-streaming responses don't have .close(), but the underlying
            # HTTP response should be closed to return the connection to pool.
            # ChatCompletion objects are already fully consumed, so no-op is fine.
            if response is not None:
                raw = getattr(response, 'raw', None)
                try:
                    if raw is not None:
                        raw.close()
                except Exception:
                    pass

    def close(self) -> None:
        """Flush the shared client cache. Closes all cached httpx connections cleanly."""
        flush_client_cache()

    def convert_messages_to_dicts(self,
                                  messages: List[Message],
                                  generate_cfg: Optional[dict] = None) -> List[dict]:
        # TODO: Change when the VLLM deployed model needs to pass reasoning_complete.
        #  At this time, in order to be compatible with lower versions of vLLM,
        #  and reasoning content is currently not useful
        messages = [format_as_text_message(msg, add_upload_info=False) for msg in messages]
        messages = [msg.model_dump() for msg in messages]
        messages = self._conv_agent_cascade_messages_to_oai(
            messages,
            echo_reasoning_blocks=self.supports_encrypted_reasoning,
            echo_gemini_thought_signature=self.supports_thought_signature)

        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(f'LLM Input: \n{pformat(messages, indent=2)}')
        return messages
