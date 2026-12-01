"""Async REST client for AgentCascade's E2E-encrypted API.

Mirrors the client side of AC's X25519 + AES-GCM scheme (see api_server.py
around lines 868-966):

    GET  /api/keys       -> {public_key: b64, algorithm: 'X25519'}   (open)
    POST /api/handshake  -> {session_token}                          (client sends its pub key)
    POST /api/message    -> {status, queued, target}                 (AES-GCM encrypted payload)
    GET  /api/status     -> {generating, ...}                        (requires valid token)
    GET  /api/state      -> {'messages': [...], 'generating': ...}   (open, no token)

The session_token is in-memory on the AC side with NO TTL, so it only becomes
invalid after an AC restart or a wrong token. We cache ``(token, shared_secret)``.
``inject_message`` re-handshakes exactly once on a 401; ``get_status`` invalidates
the cached token on a 401 and raises, leaving the recovery to its caller (the
waiter re-resolves the token each poll via ``ensure_token()``).
"""

import asyncio
import base64
import json
import os
from typing import Any, Dict, Optional, Tuple

import httpx
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from agent_cascade.log import logger
from agent_cascade.settings import TG_HTTP_REQUEST_TIMEOUT_SEC


class ACError(Exception):
    """Raised when an AC call fails in a way the caller should surface.

    ``status_code`` carries the HTTP status when the failure came from a REST
    response, so a caller can branch on it (e.g. map 404/503/501 from a job
    trigger to a friendly reply). It is ``None`` for non-HTTP failures
    (connection drops, an exhausted re-handshake retry loop).
    """

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def encrypt_payload(text: str, target: str, shared_secret: bytes) -> Tuple[str, str]:
    """Encrypt ``{target, text}`` with AES-GCM.

    Returns ``(payload_b64, nonce_b64)`` using a fresh 12-byte random nonce,
    exactly the shape AC's /api/message expects.
    """
    inner = json.dumps({'target': target, 'text': text}).encode('utf-8')
    aesgcm = AESGCM(shared_secret)
    nonce = os.urandom(12)  # standard 96-bit GCM nonce
    ciphertext = aesgcm.encrypt(nonce, inner, None)
    return (
        base64.b64encode(ciphertext).decode('utf-8'),
        base64.b64encode(nonce).decode('utf-8'),
    )


class ACClient:
    """Cached, async client for the AgentCascade REST API."""

    def __init__(self, base_url: str, target_agent: str = '',
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.base_url = (base_url or '').rstrip('/')
        self.target_agent = target_agent
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._token: Optional[str] = None
        self._shared_secret: Optional[bytes] = None
        self._lock = asyncio.Lock()

    # ── lifecycle ────────────────────────────────────────────────
    async def __aenter__(self) -> 'ACClient':
        await self.open()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def open(self) -> None:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                transport=self._transport,
                timeout=httpx.Timeout(TG_HTTP_REQUEST_TIMEOUT_SEC),
            )

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    # ── handshake / token cache ──────────────────────────────────
    async def get_keys(self) -> Dict[str, Any]:
        """GET /api/keys (open). Returns {'public_key': b64, 'algorithm': ...}."""
        resp = await self._request('GET', '/api/keys')
        return resp.json()

    async def handshake(self) -> Tuple[str, bytes]:
        """Perform a fresh X25519 handshake. Returns (token, shared_secret)."""
        keys = await self.get_keys()
        server_pub_b64 = keys.get('public_key')
        if not server_pub_b64:
            raise ACError(f"/api/keys returned no public_key: {keys!r}")

        client_private = x25519.X25519PrivateKey.generate()
        client_pub_b64 = base64.b64encode(
            client_private.public_key().public_bytes_raw()
        ).decode('utf-8')

        resp = await self._request('POST', '/api/handshake', json={'public_key': client_pub_b64})
        if resp.status_code != 200:
            raise ACError(f"/api/handshake failed ({resp.status_code}): {resp.text[:200]}")
        token = resp.json().get('session_token')
        if not token:
            raise ACError(f"/api/handshake returned no session_token: {resp.text[:200]}")

        server_public_key = x25519.X25519PublicKey.from_public_bytes(
            base64.b64decode(server_pub_b64)
        )
        shared_secret = client_private.exchange(server_public_key)
        return token, shared_secret

    async def ensure_token(self) -> Tuple[str, bytes]:
        """Return a cached (token, shared_secret), handshaking lazily if needed."""
        async with self._lock:
            if self._token is None or self._shared_secret is None:
                self._token, self._shared_secret = await self.handshake()
                logger.info('AC handshake complete; session token cached')
            return self._token, self._shared_secret

    def invalidate_token(self) -> None:
        """Drop the cached token so the next call re-handshakes."""
        self._token = None
        self._shared_secret = None

    # ── high-level calls (with 401 retry) ────────────────────────
    async def inject_message(self, text: str, target: Optional[str] = None) -> Dict[str, Any]:
        """Encrypt and POST /api/message. Re-handshakes once on 401."""
        target = target or self.target_agent
        for attempt in (1, 2):
            token, secret = await self.ensure_token()
            payload_b64, nonce_b64 = encrypt_payload(text, target, secret)
            resp = await self._request('POST', '/api/message', json={
                'session_token': token,
                'payload': payload_b64,
                'nonce': nonce_b64,
            })
            if resp.status_code == 401 and attempt == 1:
                logger.warning('AC /api/message 401; re-handshaking and retrying once')
                self.invalidate_token()
                continue
            if resp.status_code != 200:
                raise ACError(f"/api/message failed ({resp.status_code}): {resp.text[:300]}")
            return resp.json()
        # Unreachable, but keeps type-checkers happy.
        raise ACError('/api/message retry loop exhausted')

    async def get_status(self, token: str) -> Dict[str, Any]:
        """GET /api/status?token=... (requires a valid token)."""
        resp = await self._request('GET', '/api/status', params={'token': token})
        if resp.status_code == 401:
            # Token went stale (e.g. AC restarted) -> force re-handshake next time.
            self.invalidate_token()
            raise ACError('AC /api/status 401 (session token invalid)')
        if resp.status_code != 200:
            raise ACError(f"/api/status failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()

    async def get_state(self) -> Dict[str, Any]:
        """GET /api/state (open, no token). Returns full build_state() dict."""
        resp = await self._request('GET', '/api/state')
        if resp.status_code != 200:
            raise ACError(f"/api/state failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()

    # ── system-command calls (Phase 2) ───────────────────────────
    # Thin wrappers over the Phase 1 REST endpoints. Token-auth ones (including
    # approve/reject, gated by session_token as of BUG_0420 SEC-02) follow the
    # get_status pattern via _token_post: ensure_token() + one re-handshake on 401.
    # reset is the one remaining OPEN command here (loopback only, no token).

    async def _token_post(self, path: str, body: Dict[str, Any],
                          extra_params: Dict[str, Any] = None) -> Dict[str, Any]:
        """POST ``path`` with the session token as a QUERY param; re-handshake once on 401.

        The Phase 1 command endpoints read the token from the query string
        (``token: str = None`` in the FastAPI signature), NOT from the JSON body —
        same convention as get_status(). Sending it in the body would 401.
        ``extra_params`` merges additional query params alongside the token (e.g.
        ``reject``'s ``reason``); omitted by callers that need only the token.
        """
        for attempt in (1, 2):
            token = (await self.ensure_token())[0]
            req_params = {'token': token}
            if extra_params:
                req_params.update(extra_params)
            resp = await self._request('POST', path, params=req_params, json=body)
            if resp.status_code == 401 and attempt == 1:
                logger.warning('AC %s 401; re-handshaking and retrying once', path)
                self.invalidate_token()
                continue
            if resp.status_code != 200:
                raise ACError(f"{path} failed ({resp.status_code}): {resp.text[:300]}")
            return resp.json()
        raise ACError(f'{path} retry loop exhausted')

    async def _token_get(self, path: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        """GET ``path`` with the session token as a QUERY param; re-handshake once on 401.

        GET twin of :meth:`_token_post` — the stack endpoints read the token from the
        query string like ``get_status()``. Used by :meth:`list_stacks`.
        """
        for attempt in (1, 2):
            token = (await self.ensure_token())[0]
            req_params = dict(params or {})
            req_params['token'] = token
            resp = await self._request('GET', path, params=req_params)
            if resp.status_code == 401 and attempt == 1:
                logger.warning('AC %s 401; re-handshaking and retrying once', path)
                self.invalidate_token()
                continue
            if resp.status_code != 200:
                raise ACError(f"{path} failed ({resp.status_code}): {resp.text[:300]}")
            return resp.json()
        raise ACError(f'{path} retry loop exhausted')

    async def list_stacks(self) -> Dict[str, Any]:
        """GET /api/stacks (session_token) — active + parked stacks and their snapshots."""
        return await self._token_get('/api/stacks')

    async def swap_stack(self, target_stack_id: str) -> Dict[str, Any]:
        """POST /api/stacks/swap (session_token) — activate ``target_stack_id``."""
        return await self._token_post('/api/stacks/swap', {'target_stack_id': target_stack_id})

    async def snapshot_stack(self, stack_id: Optional[str] = None) -> Dict[str, Any]:
        """POST /api/stacks/{stack_id}/snapshot (session_token) — capture a fleet snapshot.

        ``stack_id`` is required by the REST path segment; callers pass the live
        (active) stack id for a manual snapshot of the running fleet. A missing id
        would interpolate ``None`` into the path segment, so it is rejected here.
        """
        if not stack_id:
            raise ValueError('snapshot_stack requires a non-empty stack_id')
        return await self._token_post(f'/api/stacks/{stack_id}/snapshot', {})

    async def trigger_job(self, job_id: str, payload: Any = None,
                          effort: Optional[str] = None) -> Dict[str, Any]:
        """POST /api/jobs/trigger (session_token) — queue an event job (BUG_0377).

        Unlike :meth:`_token_post`, the trigger endpoint answers **202 Accepted** on
        success (the run is queued on the pool's serial worker, not completed inline),
        so 202 is treated as success here. ``payload`` is forwarded verbatim as the
        job's trigger payload. A non-success status is raised as :class:`ACError` with
        ``status_code`` set, so a caller can map 404 (unknown/disabled job), 503 (job
        stack full) and 501 (swap disabled) to a friendly reply rather than a raw
        error string. Re-handshakes once on 401 like the other token-auth calls.

        ``effort`` is an optional per-trigger notch override forwarded as an ``effort``
        body field; when ``None`` the key is omitted so the server keeps the job's
        configured effort.
        """
        body = {'job_id': job_id, 'payload': payload}
        if effort is not None:
            body['effort'] = effort
        for attempt in (1, 2):
            token = (await self.ensure_token())[0]
            resp = await self._request(
                'POST', '/api/jobs/trigger', params={'token': token}, json=body)
            if resp.status_code == 401 and attempt == 1:
                logger.warning('AC /api/jobs/trigger 401; re-handshaking and retrying once')
                self.invalidate_token()
                continue
            if resp.status_code == 202:
                return resp.json()
            if resp.status_code >= 400:
                raise ACError(
                    f'/api/jobs/trigger failed ({resp.status_code}): {resp.text[:300]}',
                    status_code=resp.status_code)
            return resp.json()
        raise ACError('/api/jobs/trigger retry loop exhausted')

    async def approve(self, request_id: str) -> Dict[str, Any]:
        """POST /api/approve/{request_id} (session_token)."""
        return await self._token_post(f'/api/approve/{request_id}', {})

    async def reject(self, request_id: str, reason: str = 'Rejected by user') -> Dict[str, Any]:
        """POST /api/reject/{request_id}?reason=... (session_token)."""
        return await self._token_post(
            f'/api/reject/{request_id}', {}, extra_params={'reason': reason})

    async def stop(self) -> Dict[str, Any]:
        """POST /api/stop (session_token)."""
        return await self._token_post('/api/stop', {})

    async def save_kv(self, instance_name: str = None) -> Dict[str, Any]:
        """POST /api/state/save (session_token) — manual KV-state save.

        Mirrors the Web UI's Save button: same core (``do_save_kv``), same structured
        result dict (``status``/``reason``/``message``). ``instance_name`` is optional —
        the server falls back to the current session instance when omitted.
        """
        return await self._token_post('/api/state/save',
                                      {'instance_name': instance_name} if instance_name else {})

    async def load_kv(self, instance_name: str = None) -> Dict[str, Any]:
        """POST /api/state/load (session_token) — manual KV-state load."""
        return await self._token_post('/api/state/load',
                                      {'instance_name': instance_name} if instance_name else {})

    async def restart(self) -> Dict[str, Any]:
        """POST /api/restart (session_token). The AC process exits right after replying.

        The server spawns a detached child and then os._exit(0)s, which can preempt the
        HTTP 200 — so a connection reset/timeout here does NOT mean the restart failed;
        it is treated as success (the /restart request was delivered). A 401 still
        re-handshakes once before being raised.
        """
        for attempt in (1, 2):
            token = (await self.ensure_token())[0]
            try:
                resp = await self._request('POST', '/api/restart', params={'token': token}, json={})
            except httpx.HTTPError as e:
                logger.warning('AC /api/restart connection dropped (%s) — treating as success '
                               '(the AC process exits right after the request)', e)
                return {'status': 'restarting'}
            if resp.status_code == 401 and attempt == 1:
                # Token went stale (e.g. AC restarted since our last handshake) — retry once.
                logger.warning('AC /api/restart 401; re-handshaking and retrying once')
                self.invalidate_token()
                continue
            break
        if resp.status_code != 200:
            raise ACError(f"/api/restart failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()

    async def reset(self) -> Dict[str, Any]:
        """POST /api/reset (open endpoint) — start a new session."""
        resp = await self._request('POST', '/api/reset')
        if resp.status_code != 200:
            raise ACError(f"/api/reset failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()

    async def set_auto_security(self, enabled: bool) -> Dict[str, Any]:
        """POST /api/auto_security (session_token)."""
        return await self._token_post('/api/auto_security', {'enabled': bool(enabled)})

    async def set_afk(self, enabled: bool, mode: Optional[str] = None) -> Dict[str, Any]:
        """POST /api/afk (session_token) — toggle the server-backed AFK flag.

        ``mode`` ('basic' | 'admin') selects the idle-nudge behavior; it is sent only when
        given, so a toggle-only on/off call leaves the stored mode untouched (the server
        preserves it). The time-based approval timeout is a separate feature; it is no
        longer sent here.
        """
        body = {'enabled': bool(enabled)}
        if mode is not None:
            body['mode'] = mode
        return await self._token_post('/api/afk', body)

    async def set_effort(self, level: str) -> Dict[str, Any]:
        """PATCH /api/settings (OPEN endpoint) — set the effort notch.

        Sends the bare-delta body {'effort_level': level}; the server applies it through
        the same pipeline as the Web UI's update_settings (registry-validated). No token:
        the endpoint takes none (api_server.py:2008). Returns
        {'revision', 'applied', 'rejected'}; the caller inspects 'applied'/'rejected'.
        """
        resp = await self._request('PATCH', '/api/settings', json={'effort_level': level})
        if resp.status_code != 200:
            raise ACError(f"/api/settings failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()

    async def restore_session(self, name: str) -> Dict[str, Any]:
        """POST /api/session/restore (session_token)."""
        return await self._token_post('/api/session/restore', {'name': name})

    # ── low-level helper ─────────────────────────────────────────
    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        if self._client is None or self._client.is_closed:
            await self.open()
        assert self._client is not None
        try:
            return await self._client.request(method, path, **kwargs)
        except httpx.TransportError as e:
            # Transport-level failure (stale pooled socket after idle, OS sleep/wake,
            # NAT expiry; covers ConnectError/ReadTimeout/RemoteProtocolError). Drop
            # the connection and retry ONCE on a fresh AsyncClient — this is the
            # reconnect that makes the stale-socket case recoverable. We do NOT catch
            # httpx.HTTPStatusError (4xx/5xx): those are application-level responses
            # handled by the callers, not transport failures. Token cache is untouched
            # (open()/close() only touch _client), so no re-handshake is forced here.
            logger.warning('AC %s %s transport error (%s); reconnecting and retrying once',
                           method, path, e)
            await self.close()   # aclose() + _client=None
            await self.open()    # fresh AsyncClient (fresh connection pool)
            assert self._client is not None
            return await self._client.request(method, path, **kwargs)
