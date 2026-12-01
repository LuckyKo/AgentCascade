"""Hermetic unit tests for the v1 Telegram bridge (agent_cascade/telegram_bridge).

No network, no real Telegram bot, no running AC. The AC HTTP surface is mocked
with httpx.MockTransport; the PTB Bot is a MagicMock. Crypto uses the real
``cryptography`` library so the X25519+AES-GCM round-trip is genuinely exercised.

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_telegram_bridge.py -v -o addopts="" --timeout=60
"""

import asyncio
import base64
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Ensure top-level imports work (mirror tests/test_api_endpoints.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.telegram_bridge.ac_client import ACClient, ACError, encrypt_payload  # noqa: E402
from agent_cascade.telegram_bridge.bot import _safe_send, _send_one, chunk_text, on_message  # noqa: E402
from agent_cascade.telegram_bridge.commands import (  # noqa: E402
    COMMANDS,
    parse_command,
)
from agent_cascade.telegram_bridge.config import BridgeConfig  # noqa: E402
from agent_cascade.telegram_bridge.waiter import (  # noqa: E402
    WaiterResult,
    wait_for_completion,
)


def _extract_final_message(state):
    """Last assistant message text from an /api/state payload (multimodal list content
    flattened). Kept as a test helper: final-answer delivery is now push-based at run end
    (plans/tg-bridge-push-model_PLAN.md), so the bridge package no longer ships this reader."""
    msgs = (state or {}).get('messages') or []
    for m in reversed(msgs):
        if m.get('role') != 'assistant':
            continue
        c = m.get('content', '')
        if isinstance(c, list):
            parts = [p.get('text', '') if isinstance(p, dict) else str(p) for p in c]
            return ''.join(parts)
        return c or ''
    return ''

# Deliberately fake Telegram user IDs for tests — never a real identifier, so
# no personal data is ever committed.
FAKE_ALLOWED_USER_ID = 1111111111
FAKE_STRANGER_USER_ID = 9999999999


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(coro):
    """Run an async coroutine to completion on a fresh event loop."""
    return asyncio.new_event_loop().run_until_complete(coro)


class _MockACServer:
    """Implements the AC endpoints in-process for httpx.MockTransport.

    Mirrors api_server.py's crypto scheme so the bridge's client-side handshake
    is validated against a faithful server-side implementation. Tracks call counts
    and can simulate a stale token (401) on demand.
    """

    def __init__(self):
        self.server_private = x25519.X25519PrivateKey.generate()
        self.server_public_bytes = self.server_private.public_key().public_bytes_raw()
        self.sessions = {}          # token -> shared_secret (bytes)
        self.injected = []          # list of decrypted {target, text}
        self.status_calls = 0
        self.state_calls = 0
        self.command_calls = []     # paths of command endpoints hit (token-auth)
        self.fail_status_once_with_401 = False
        self._status_script = []    # queued 'generating' values to return in order
        self.settings_patches = []   # JSON bodies of PATCH /api/settings (open endpoint)
        self.settings_params = []    # query params of each PATCH /api/settings (assert no token)
        self.settings_revision = 1   # echoed in the PATCH /api/settings response

    def _server_handshake(self, client_pub_b64: str) -> bytes:
        client_public_key = x25519.X25519PublicKey.from_public_bytes(
            base64.b64decode(client_pub_b64))
        return self.server_private.exchange(client_public_key)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == '/api/keys':
            return httpx.Response(200, json={
                'public_key': base64.b64encode(self.server_public_bytes).decode('utf-8'),
                'algorithm': 'X25519',
            })

        if path == '/api/handshake':
            data = json.loads(request.content)
            client_pub = data.get('public_key')
            if not client_pub:
                return httpx.Response(400, json={'message': 'Missing public_key'})
            shared_secret = self._server_handshake(client_pub)
            token = f"tok_{len(self.sessions)}"
            self.sessions[token] = shared_secret
            return httpx.Response(200, json={'session_token': token})

        if path == '/api/message':
            data = json.loads(request.content)
            token = data.get('session_token')
            secret = self.sessions.get(token)
            if secret is None:
                return httpx.Response(401, json={'message': 'Invalid or expired session token'})
            try:
                aesgcm = AESGCM(secret)
                plain = aesgcm.decrypt(
                    base64.b64decode(data['nonce']),
                    base64.b64decode(data['payload']),
                    None,
                )
                payload = json.loads(plain.decode('utf-8'))
            except Exception as e:  # noqa: BLE001 - surface as AC's 400
                return httpx.Response(400, json={'message': f"Decryption failed: {e}"})
            self.injected.append(payload)
            return httpx.Response(200, json={
                'status': 'success', 'queued': True, 'target': payload.get('target')})

        if path == '/api/status':
            token = request.url.params.get('token')
            self.status_calls += 1
            if self.fail_status_once_with_401:
                self.fail_status_once_with_401 = False
                return httpx.Response(401, json={'message': 'Invalid session token'})
            if token not in self.sessions:
                return httpx.Response(401, json={'message': 'Invalid session token'})
            generating = (self._status_script.pop(0)
                          if self._status_script else False)
            return httpx.Response(200, json={
                'generating': generating, 'active_agent': 'Maine', 'agents': [],
                'active_stack': [], 'instance_halted': False})

        if path == '/api/state':
            self.state_calls += 1
            return httpx.Response(200, json=self._state_payload())

        # Command endpoints read the token from the QUERY string (mirrors the real
        # api_server.py signatures `token: str = None`). A body-only token must 401.
        if path in ('/api/stop', '/api/restart', '/api/auto_security',
                    '/api/afk', '/api/session/restore'):
            self.command_calls.append(path)
            token = request.url.params.get('token')
            if not token or token not in self.sessions:
                return httpx.Response(401, json={'message': 'Invalid session token'})
            return httpx.Response(200, json={'status': 'ok', 'path': path})

        # PATCH /api/settings is an OPEN endpoint (mirrors api_server.py:2008 — no token
        # parameter, no auth check). Echo an applied set so set_effort sees success.
        if request.method == 'PATCH' and path == '/api/settings':
            body = json.loads(request.content)
            self.settings_patches.append(body)
            self.settings_params.append(dict(request.url.params))
            return httpx.Response(200, json={
                'revision': self.settings_revision,
                'applied': {'effort_level': body.get('effort_level')},
                'rejected': {}})

        return httpx.Response(404, json={'message': f'no route {path}'})

    def _state_payload(self):
        return {
            'agents': [],
            'messages': [
                {'role': 'user', 'content': 'do the thing'},
                {'role': 'assistant', 'content': 'thinking…', 'function_call': {'name': 'x'}},
                {'role': 'tool', 'content': 'ok'},
                {'role': 'assistant', 'content': self.final_text},
            ],
            'agent_instances': {},
            'active_stack': [],
            'generating': False,
            'session_name': 'Maine',
        }

    @property
    def final_text(self):
        return getattr(self, '_final_text', 'The final answer.')


def _make_client(mock: _MockACServer) -> ACClient:
    transport = httpx.MockTransport(mock.handle)
    return ACClient(base_url='http://127.0.0.1:12345', target_agent='Maine',
                    transport=transport)


# ---------------------------------------------------------------------------
# 1. Crypto round-trip (X25519 + AES-GCM) against a mocked AC server
# ---------------------------------------------------------------------------

def test_crypto_round_trip_handshake_and_encrypt():
    """Ephemeral X25519 keypair + mocked /api/keys & /api/handshake; the bridge's
    encrypt_payload output must decrypt (server-side) to {target, text}."""
    mock = _MockACServer()
    client = _make_client(mock)

    async def go():
        await client.open()
        token, secret = await client.handshake()
        assert token in mock.sessions  # server accepted our public key
        payload_b64, nonce_b64 = encrypt_payload('hello world', 'Maine', secret)
        # Server-side decrypt (mirrors api_server.py /api/message):
        aesgcm = AESGCM(mock.sessions[token])
        plain = aesgcm.decrypt(base64.b64decode(nonce_b64),
                               base64.b64decode(payload_b64), None)
        return json.loads(plain.decode('utf-8'))

    result = _run(go())
    assert result == {'target': 'Maine', 'text': 'hello world'}


def test_inject_message_payload_shape_and_full_round_trip():
    """inject_message sends {session_token, payload, nonce} and the server decrypts it."""
    mock = _MockACServer()
    client = _make_client(mock)

    async def go():
        await client.open()
        resp = await client.inject_message('run the build', target='Maine')
        await client.close()
        return resp

    resp = _run(go())
    assert resp['status'] == 'success' and resp['queued'] is True
    # Exactly one decrypted payload reached the (mock) server:
    assert mock.injected == [{'target': 'Maine', 'text': 'run the build'}]


def test_encrypt_payload_nonce_is_12_bytes_and_b64():
    secret = AESGCM.generate_key(256)  # 32-byte key, like a real shared secret
    payload_b64, nonce_b64 = encrypt_payload('x', 'Maine', secret)
    assert len(base64.b64decode(nonce_b64)) == 12
    base64.b64decode(payload_b64)  # must be valid b64


def test_default_client_injects_empty_target_for_root_resolution():
    """Regression: with no explicit target, the ACClient default is empty (not a
    hardcoded agent name), so inject_message sends an EMPTY `target`. The AC API then
    resolves it to the root orchestrator:
    `target = payload.get('target') or session.get('session_name', DEFAULT_SESSION_NAME)`
    (api_server.py /api/message). A non-matching hardcoded name used to enqueue to a
    non-existent agent; an empty string is what lets root resolution happen."""
    mock = _MockACServer()
    transport = httpx.MockTransport(mock.handle)
    client = ACClient(base_url='http://127.0.0.1:12345', transport=transport)  # default target_agent=''
    assert client.target_agent == ''

    async def go():
        await client.open()
        resp = await client.inject_message('hello root')  # no target arg -> default ''
        await client.close()
        return resp

    resp = _run(go())
    assert resp['status'] == 'success' and resp['queued'] is True
    # The server received an EMPTY target — the root-resolution path.
    assert mock.injected == [{'target': '', 'text': 'hello root'}]


def test_inject_message_explicit_target_still_overrides():
    """An explicit/overridden target (TG_TARGET_AGENT path) still reaches the server
    verbatim — proves the empty default does not strip legitimate overrides."""
    mock = _MockACServer()
    transport = httpx.MockTransport(mock.handle)
    client = ACClient(base_url='http://127.0.0.1:12345', target_agent='worker7',
                      transport=transport)
    assert client.target_agent == 'worker7'

    async def go():
        await client.open()
        await client.inject_message('go')  # no per-call target -> client default 'worker7'
        await client.close()

    _run(go())
    assert mock.injected == [{'target': 'worker7', 'text': 'go'}]


# ---------------------------------------------------------------------------
# 2. Waiter: poll status until generating==false, then read last assistant msg
# ---------------------------------------------------------------------------

def test_waiter_returns_last_assistant_message():
    """wait_for_completion reports FINISHED; the /api/state payload carries the last
    assistant message (read via the local _extract_final_message helper — the waiter no
    longer fetches or sends it itself since final-answer delivery moved to push-based
    delivery)."""
    mock = _MockACServer()
    mock._status_script = [True, True, False]   # generating true twice, then false
    client = _make_client(mock)

    async def go():
        await client.open()
        result = await wait_for_completion(client, poll_interval=0.01, timeout=5)
        assert result.status == WaiterResult.FINISHED
        state = await client.get_state()
        text = _extract_final_message(state)
        await client.close()
        return text

    text = _run(go())
    assert text == 'The final answer.'
    assert mock.status_calls >= 3
    assert mock.state_calls == 1


def test_waiter_timeout_returns_false():
    mock = _MockACServer()
    mock._status_script = [True] * 1000   # always generating (reachable, just busy)
    client = _make_client(mock)

    async def go():
        await client.open()
        result = await wait_for_completion(client, poll_interval=0.02, timeout=0.15,
                                           offline_after=999)   # keep it a pure timeout
        await client.close()
        return result.status

    assert _run(go()) == WaiterResult.TIMEOUT


def test_waiter_detects_offline_ac():
    """When AC is unreachable (connection error), the waiter reports OFFLINE."""
    mock = _MockACServer()

    def offline_handle(request: httpx.Request) -> httpx.Response:
        # /api/keys & /api/handshake work, but /api/status always fails to connect.
        if request.url.path == '/api/status':
            raise httpx.ConnectError('connection refused')
        return mock.handle(request)

    transport = httpx.MockTransport(offline_handle)
    client = ACClient(base_url='http://127.0.0.1:12345', target_agent='Maine',
                      transport=transport)

    async def go():
        await client.open()
        result = await wait_for_completion(client, poll_interval=0.02, timeout=5,
                                           offline_after=0.1)
        await client.close()
        return result.status

    assert _run(go()) == WaiterResult.OFFLINE


def test_extract_final_message_handles_multimodal_list_content():
    state = {'messages': [
        {'role': 'user', 'content': 'q'},
        {'role': 'assistant', 'content': [{'type': 'text', 'text': 'A'}]},
        {'role': 'assistant', 'content': [{'type': 'text', 'text': 'B'}, 'C']},
    ]}
    assert _extract_final_message(state) == 'BC'


def test_extract_final_message_no_assistant_returns_empty():
    assert _extract_final_message({'messages': [{'role': 'user', 'content': 'x'}]}) == ''
    assert _extract_final_message({}) == ''


# ---------------------------------------------------------------------------
# 3. Chunking: >4096-char reply split correctly, all parts <= limit, lossless
# ---------------------------------------------------------------------------

def test_chunk_text_lossless_and_within_limit():
    # A long multi-paragraph text well over the hard limit.
    paragraph = 'Line one of a paragraph.\nSecond line here.\n' * 3
    text = (paragraph + '\n') * 40   # ~ several thousand chars
    assert len(text) > 4096
    parts = chunk_text(text, limit=4096)
    assert all(len(p) <= 4096 for p in parts)
    assert ''.join(parts) == text


def test_chunk_text_exact_boundaries():
    assert chunk_text('', limit=4096) == []
    short = 'a' * 4096
    assert chunk_text(short, limit=4096) == [short]
    over = 'a' * 4097   # single line longer than limit -> hard split
    parts = chunk_text(over, limit=4096)
    assert all(len(p) <= 4096 for p in parts)
    assert ''.join(parts) == over


def test_send_chunked_sends_all_parts_in_order():
    bot = MagicMock()
    # Make send_message a no-op coroutine.
    async def _noop(**kwargs):
        return None
    bot.send_message.side_effect = lambda **kw: _noop()

    text = ('word ' * 1000).strip()   # ~5000 chars, single logical line with spaces
    assert len(text) > 4096
    _run(_safe_send(bot, chat_id=42, text=text))

    sent = [c.kwargs['text'] for c in bot.send_message.call_args_list]
    assert all(len(p) <= 4096 for p in sent)
    assert ''.join(sent) == text
    # Every call targeted the right chat.
    assert all(c.kwargs.get('chat_id') == 42 for c in bot.send_message.call_args_list)


# ---------------------------------------------------------------------------
# 4. Auth gate: non-allowlisted user -> no AC call, no reply
# ---------------------------------------------------------------------------

def _make_update(user_id, text='hello', chat_id=100, *, photo=None, document=None, caption=None):
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = chat_id
    update.message.text = text
    # Parity with bot.on_message's media reads: a plain-text update has no
    # photo/document/caption. MagicMock would auto-create these as truthy Mocks,
    # which would route text tests into the media branch — so pin them to None
    # unless a caller supplies real values (see stub-mock-attribute-parity).
    update.message.photo = photo
    update.message.document = document
    update.message.caption = caption
    return update


def test_auth_gate_rejects_non_allowlisted_user():
    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    ac.inject_message = MagicMock(side_effect=AssertionError('AC must not be called'))
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock()

    update = _make_update(user_id=FAKE_STRANGER_USER_ID)   # NOT in allowlist
    _run(on_message(update, context))

    ac.inject_message.assert_not_called()
    context.bot.send_message.assert_not_called()


def test_auth_gate_allows_listed_user_and_injects():
    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()

    async def _inject(text, target=None):
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    # Prevent the spawned waiter from actually running against a mock AC.
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    async def go():
        await on_message(_make_update(user_id=FAKE_ALLOWED_USER_ID, text='do it'), context)
        # Drain the fire-and-forget waiter task so no pending task leaks out of the loop.
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())
    ac.inject_message.assert_called_once()


def test_auth_gate_ignores_empty_text():
    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    ac.inject_message = MagicMock(side_effect=AssertionError('must not inject empty'))
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock()

    _run(on_message(_make_update(FAKE_ALLOWED_USER_ID, text='   '), context))
    ac.inject_message.assert_not_called()


def test_on_message_stores_last_chat_id_in_bot_data():
    """on_message persists chat_id into bot_data so notify_user can find it later."""
    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()

    async def _inject(text, target=None):
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    async def go():
        await on_message(_make_update(user_id=FAKE_ALLOWED_USER_ID, text='hi', chat_id=777), context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())
    assert context.bot_data['last_chat_id'] == 777


# ---------------------------------------------------------------------------
# 4b. Inbound media: photos / image documents -> markdown data-URI (image-receive)
# ---------------------------------------------------------------------------

def test_on_message_forwards_photo_as_image_data_uri():
    """A photo-only update (no .text) must NOT be dropped: it is downloaded via
    PTB get_file/download_as_bytearray and forwarded to inject_message as a
    markdown data-URI the AC multimodal parser already understands."""
    from telegram import PhotoSize

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    injected = {}

    async def _inject(text, target=None):
        injected['text'] = text
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    known = b'\xff\xd8\xff\xe0\x00\x10JFIF' + b'fake-jpeg-bytes'
    # PTB get_file -> File whose download_as_bytearray returns the known bytes.
    context.bot.get_file = AsyncMock(return_value=MagicMock(
        download_as_bytearray=AsyncMock(return_value=bytearray(known))))

    # Largest (last) PhotoSize; file_size under the 20 MB cap so it downloads.
    photo = PhotoSize(file_id='photo1', file_unique_id='uniq1', width=100, height=100,
                      file_size=len(known))
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[photo])

    async def go():
        await on_message(update, context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())

    expected_b64 = base64.b64encode(known).decode('ascii')
    assert injected['text'] == f"![image](data:image/jpeg;base64,{expected_b64})"


def test_on_message_forwards_image_document_as_image_data_uri():
    """An image sent as a file (message.document, mime image/png) is handled the
    same way: downloaded and forwarded as a data-URI using the document's mime."""
    from telegram import Document

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    injected = {}

    async def _inject(text, target=None):
        injected['text'] = text
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    known = b'\x89PNG\r\n\x1a\n' + b'fake-png-bytes'
    context.bot.get_file = AsyncMock(return_value=MagicMock(
        download_as_bytearray=AsyncMock(return_value=bytearray(known))))

    doc = Document(file_id='doc1', file_unique_id='uniq1', file_name='pic.png',
                   mime_type='image/png', file_size=len(known))
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, document=doc)

    async def go():
        await on_message(update, context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())

    expected_b64 = base64.b64encode(known).decode('ascii')
    assert injected['text'] == f"![image](data:image/png;base64,{expected_b64})"


def test_on_message_rejects_oversized_photo_without_injecting():
    """A photo larger than the 20 MB getFile cap is NOT downloaded or injected;
    it gets a short 'too large' notice instead (matches the Bot API cap)."""
    from telegram import PhotoSize

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    ac.inject_message = MagicMock(side_effect=AssertionError('must not inject oversized'))
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    sent = {}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: sent.update(kw) or asyncio.sleep(0))

    photo = PhotoSize(file_id='big', file_unique_id='u', width=1, height=1,
                      file_size=21 * 1024 * 1024)  # 21 MB > 20 MB cap
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[photo])

    _run(on_message(update, context))

    ac.inject_message.assert_not_called()
    assert sent.get('text') == '⚠️ Image too large (max 20 MB).'


def test_on_message_selects_largest_photo():
    """A photo arrives as multiple PhotoSize in ascending resolution; on_message
    must download the LARGEST (last), not the first. Distinguished by returning
    different bytes per file_id and asserting the last one's bytes are forwarded."""
    from telegram import PhotoSize

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    injected = {}

    async def _inject(text, target=None):
        injected['text'] = text
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    payloads = {'small': b'SMALL', 'large': b'LARGE-BYTES'}

    def _get_file(file_id):
        return MagicMock(download_as_bytearray=AsyncMock(return_value=bytearray(payloads[file_id])))
    context.bot.get_file = AsyncMock(side_effect=_get_file)

    small = PhotoSize(file_id='small', file_unique_id='u1', width=10, height=10, file_size=5)
    large = PhotoSize(file_id='large', file_unique_id='u2', width=1000, height=1000, file_size=11)
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[small, large])

    async def go():
        await on_message(update, context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())

    expected_b64 = base64.b64encode(b'LARGE-BYTES').decode('ascii')
    assert injected['text'] == f"![image](data:image/jpeg;base64,{expected_b64})"


def test_on_message_ignores_non_image_document():
    """A non-image file (e.g. application/pdf) is NOT treated as an image: with no
    caption/text it is dropped, and inject_message is never called."""
    from telegram import Document

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    ac.inject_message = MagicMock(side_effect=AssertionError('must not inject a PDF'))
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock()

    doc = Document(file_id='doc1', file_unique_id='u1', file_name='report.pdf',
                   mime_type='application/pdf', file_size=100)
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, document=doc)

    _run(on_message(update, context))

    ac.inject_message.assert_not_called()


def test_on_message_composes_caption_with_image():
    """A photo WITH a caption forwards 'caption\\n![image](data-URI)' so the AC
    multimodal parser keeps the user's caption alongside the image."""
    from telegram import PhotoSize

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    injected = {}

    async def _inject(text, target=None):
        injected['text'] = text
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    known = b'captioned-photo-bytes'
    context.bot.get_file = AsyncMock(return_value=MagicMock(
        download_as_bytearray=AsyncMock(return_value=bytearray(known))))

    photo = PhotoSize(file_id='p1', file_unique_id='u1', width=100, height=100, file_size=len(known))
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[photo], caption='a cat')

    async def go():
        await on_message(update, context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())

    expected_b64 = base64.b64encode(known).decode('ascii')
    assert injected['text'] == f"a cat\n![image](data:image/jpeg;base64,{expected_b64})"


def test_on_message_photo_with_slash_caption_forwards_image_not_command():
    """A photo whose caption starts with '/' must be forwarded as an IMAGE, NOT
    dispatched as a slash-command. Locks the `file_obj is None` command gate:
    without it, text='/status\\n![image](...)' would hit dispatch_command and the
    image would be dropped."""
    from telegram import PhotoSize
    from unittest.mock import patch

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    injected = {}

    async def _inject(text, target=None):
        injected['text'] = text
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac.inject_message.side_effect = _inject

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: asyncio.sleep(0))

    known = b'slash-caption-photo-bytes'
    context.bot.get_file = AsyncMock(return_value=MagicMock(
        download_as_bytearray=AsyncMock(return_value=bytearray(known))))

    photo = PhotoSize(file_id='p1', file_unique_id='u1', width=100, height=100, file_size=len(known))
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[photo], caption='/status')

    # Patch the command dispatcher on_message would use, so we can prove it is NOT
    # called when media is present (the file_obj is None guard).
    with patch('agent_cascade.telegram_bridge.bot.dispatch_command') as dispatch_mock:
        async def go():
            await on_message(update, context)
            for t in list(context.bot_data.get('waiters', ()) or ()):
                try:
                    await asyncio.wait_for(t, timeout=1.0)
                except (asyncio.TimeoutError, Exception):
                    pass

        _run(go())
        dispatch_mock.assert_not_called()

    expected_b64 = base64.b64encode(known).decode('ascii')
    assert '![image](data:image/jpeg;base64,' in injected['text']
    assert expected_b64 in injected['text']


def test_on_message_download_failure_replies_notice_without_injecting():
    """If get_file/download raises, the handler must NOT crash and must NOT inject;
    it replies with the exact download-failure notice via _safe_send."""
    from telegram import PhotoSize
    from telegram.error import NetworkError

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    ac.inject_message = MagicMock(side_effect=AssertionError('must not inject on download failure'))
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    sent = {}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: sent.update(kw) or asyncio.sleep(0))

    # get_file raises a realistic PTB network error -> the narrowed except must catch it.
    context.bot.get_file = AsyncMock(side_effect=NetworkError('telegram getFile 502'))

    photo = PhotoSize(file_id='p1', file_unique_id='u1', width=100, height=100, file_size=10)
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[photo])

    _run(on_message(update, context))

    ac.inject_message.assert_not_called()
    assert sent.get('text') == '⚠️ Could not download image.'


def test_on_message_non_network_ptb_error_still_handled_gracefully():
    """A NON-NetworkError PTB error from get_file (Forbidden is a sibling of
    NetworkError under the TelegramError base) must STILL be caught by the widened
    except: inject_message NOT called and the 'Could not download image' notice sent.
    Proves the except covers the whole PTB error family, not just NetworkError."""
    from telegram import PhotoSize
    from telegram.error import Forbidden

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    ac = MagicMock()
    ac.inject_message = MagicMock(side_effect=AssertionError('must not inject on download failure'))
    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    sent = {}
    context.bot.send_message = MagicMock(side_effect=lambda **kw: sent.update(kw) or asyncio.sleep(0))

    # Forbidden subclasses TelegramError but NOT NetworkError -> only the widened
    # `except (TelegramError, ...)` catches it.
    context.bot.get_file = AsyncMock(side_effect=Forbidden('getFile forbidden'))

    photo = PhotoSize(file_id='p1', file_unique_id='u1', width=100, height=100, file_size=10)
    update = _make_update(user_id=FAKE_ALLOWED_USER_ID, text=None, photo=[photo])

    _run(on_message(update, context))

    ac.inject_message.assert_not_called()
    assert sent.get('text') == '⚠️ Could not download image.'


# ---------------------------------------------------------------------------
# 5. 429 handling and task-timeout path
# ---------------------------------------------------------------------------

def test_send_one_honors_retry_after_on_429():
    from telegram.error import RetryAfter

    bot = MagicMock()
    call_count = {'n': 0}

    async def _flaky(**kwargs):
        call_count['n'] += 1
        if call_count['n'] == 1:
            # Simulate Telegram's 429 with a (short) retry_after.
            raise RetryAfter(retry_after=0)   # PTB accepts int seconds or timedelta
        return None

    bot.send_message.side_effect = _flaky
    _run(_safe_send(bot, chat_id=7, text='hi'))

    assert call_count['n'] == 2   # failed once, then succeeded
    assert bot.send_message.call_args_list[0].kwargs.get('chat_id') == 7


def test_retry_after_seconds_handles_int_float_and_timedelta():
    """_retry_after_seconds must accept int, float, and timedelta forms of retry_after."""
    import datetime as _dt
    from agent_cascade.telegram_bridge.bot import _retry_after_seconds

    class _Exc:
        pass

    # int form (current PTB)
    e_int = _Exc(); e_int.retry_after = 5
    assert _retry_after_seconds(e_int, fallback=1.0) == 5.0

    # float form
    e_float = _Exc(); e_float.retry_after = 2.5
    assert _retry_after_seconds(e_float, fallback=1.0) == 2.5

    # timedelta form (upcoming PTB major)
    e_td = _Exc(); e_td.retry_after = _dt.timedelta(seconds=7, milliseconds=500)
    assert _retry_after_seconds(e_td, fallback=1.0) == pytest.approx(7.5)

    # missing attribute -> fallback
    e_none = _Exc()
    assert _retry_after_seconds(e_none, fallback=3.0) == 3.0

    # unparseable garbage -> fallback (never raises)
    e_bad = _Exc(); e_bad.retry_after = object()
    assert _retry_after_seconds(e_bad, fallback=4.0) == 4.0


def test_waiter_task_timeout_is_non_fatal_and_ceiling_gives_up():
    """A task timeout is NON-FATAL: the waiter sends a 'Still working' notice and
    keeps polling until the outer ceiling, then gives up with a final message."""
    from agent_cascade.telegram_bridge.bot import _run_waiter

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[1],
                       poll_interval_sec=0.02, task_timeout_sec=0.1,
                       task_wait_ceiling_sec=0.2)   # tiny ceiling -> loop exits fast
    mock = _MockACServer()
    mock._status_script = [True] * 100000   # never finishes -> repeated timeouts
    client = _make_client(mock)

    bot = MagicMock()
    sent_texts = []

    async def _capture(**kwargs):
        sent_texts.append(kwargs['text'])
        return None
    bot.send_message.side_effect = _capture

    async def go():
        await client.open()
        await _run_waiter(client, bot, chat_id=99, cfg=cfg)
        await client.close()

    _run(go())
    # Non-fatal: a "still working" checkpoint notice is sent (at least one).
    assert any('Still working' in t for t in sent_texts)
    # Bounded: the ceiling "giving up" message is eventually sent.
    assert any('max wait ceiling' in t for t in sent_texts)
    # The old fatal "Timed out ... check the session" notice must be gone.
    assert not any('Timed out' in t for t in sent_texts)


def test_waiter_exits_without_delivering_reply_when_ac_finishes_after_first_timeout():
    """Push-model behavior: AC finishes AFTER the first task-timeout -> the waiter sends
    a 'Still working' notice but then EXITS without fetching or sending the final message.
    Final-answer delivery moved to the once-per-run push at natural end of the root run
    (plans/tg-bridge-push-model_PLAN.md); N waiters no longer each send the same reply."""
    from agent_cascade.telegram_bridge.bot import _run_waiter

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[1],
                       poll_interval_sec=0.02, task_timeout_sec=0.1,
                       task_wait_ceiling_sec=30.0)
    mock = _MockACServer()
    # ~5s of generating (>> 0.1s first round -> that round times out), then idle:
    # the next round sees generating=False and exits WITHOUT delivering the final message.
    mock._status_script = [True] * 200 + [False]
    client = _make_client(mock)

    bot = MagicMock()
    sent_texts = []

    async def _capture(**kwargs):
        sent_texts.append(kwargs['text'])
        return None
    bot.send_message.side_effect = _capture

    async def go():
        await client.open()
        await _run_waiter(client, bot, chat_id=99, cfg=cfg)
        await client.close()

    _run(go())
    # A 'still working' checkpoint fired while AC was still generating...
    assert any('Still working' in t for t in sent_texts)
    # ...but the waiter no longer delivers the final answer itself (push model).
    assert mock.final_text not in sent_texts
    # And it did not even fetch /api/state to read a reply.
    assert mock.state_calls == 0


def test_fmt_elapsed_formats_seconds_minutes_hours():
    """_fmt_elapsed renders <60s as 'Ns', <1h as 'Nm', else 'Nh MMm'."""
    from agent_cascade.telegram_bridge.bot import _fmt_elapsed

    assert _fmt_elapsed(0) == '0s'
    assert _fmt_elapsed(45) == '45s'
    assert _fmt_elapsed(59.9) == '59s'
    assert _fmt_elapsed(60) == '1m'
    assert _fmt_elapsed(42 * 60 + 30) == '42m'
    assert _fmt_elapsed(60 * 60) == '1h 00m'
    assert _fmt_elapsed(3725) == '1h 02m'   # 1h 2m 5s -> "1h 02m"
    assert _fmt_elapsed(-5) == '0s'          # negative clamps to zero


# ---------------------------------------------------------------------------
# 6. Re-handshake on 401 (token cache invalidation)
# ---------------------------------------------------------------------------

def test_inject_re_handshakes_on_401_then_succeeds():
    """First /api/message returns 401 (stale token); client re-handshakes once and retries."""
    mock = _MockACServer()
    # Make the server reject a specific token exactly once, then accept it again —
    # this simulates an AC restart that invalidates our cached session token.
    rejected_once = {'done': False}

    original_handle = mock.handle

    def flaky_handle(request: httpx.Request) -> httpx.Response:
        if (request.url.path == '/api/message' and not rejected_once['done']):
            data = json.loads(request.content)
            if data.get('session_token') == 'tok_0':
                rejected_once['done'] = True
                return httpx.Response(401, json={'message': 'Invalid or expired session token'})
        return original_handle(request)

    transport = httpx.MockTransport(flaky_handle)
    client = ACClient(base_url='http://127.0.0.1:12345', target_agent='Maine',
                      transport=transport)

    async def go():
        await client.open()
        resp = await client.inject_message('after restart', target='Maine')
        await client.close()
        return resp, rejected_once['done']

    resp, did_reject = _run(go())
    assert did_reject is True                 # the 401 path was actually exercised
    assert resp['status'] == 'success'        # ...and the retry after re-handshake worked
    assert mock.injected == [{'target': 'Maine', 'text': 'after restart'}]


def test_restart_treats_dropped_connection_as_success():
    """CHECKPOINT 2: os._exit(0) in AC can preempt the HTTP 200 — a connection reset on
    /api/restart must NOT raise (the request was delivered; the process is exiting by
    design), so the TG user still gets the "Restarting…" confirmation."""
    def reset_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/restart':
            raise httpx.ConnectError('connection reset by peer')
        return _MockACServer().handle(request)

    transport = httpx.MockTransport(reset_handler)
    client = ACClient(base_url='http://127.0.0.1:12345', target_agent='Maine',
                      transport=transport)

    async def go():
        await client.open()
        try:
            return await client.restart()
        finally:
            await client.close()

    result = _run(go())
    assert result == {'status': 'restarting'}


def test_restart_still_raises_on_non_200_response():
    """CHECKPOINT 2 (negative): a real HTTP error response (e.g. 500) is still raised —
    only transport-level drops are treated as success."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/restart':
            return httpx.Response(500, json={'message': 'boom'})
        return _MockACServer().handle(request)

    transport = httpx.MockTransport(handler)
    client = ACClient(base_url='http://127.0.0.1:12345', target_agent='Maine',
                      transport=transport)

    async def go():
        await client.open()
        try:
            return await client.restart()
        finally:
            await client.close()

    with pytest.raises(ACError, match=r'/api/restart failed \(500\)'):
        _run(go())


# ---------------------------------------------------------------------------
# 7. run_bridge launcher (env-var handling)
# ---------------------------------------------------------------------------

def test_run_bridge_apply_env_sets_unset_vars_and_enables(monkeypatch):
    """apply_env fills unset vars from CLI args and force-enables the bridge."""
    from types import SimpleNamespace
    from agent_cascade.telegram_bridge.run_bridge import apply_env

    # Start from a clean slate for the relevant keys.
    for k in ('AC_BASE_URL', 'ALLOWED_USERS', 'TG_TARGET_AGENT',
              'TG_POLL_INTERVAL_SEC', 'TG_TASK_TIMEOUT_SEC', 'TG_BRIDGE_ENABLED'):
        monkeypatch.delenv(k, raising=False)

    args = SimpleNamespace(
        base_url='http://127.0.0.1:8126', allowed_users=str(FAKE_ALLOWED_USER_ID),
        target_agent=None, poll_interval_sec='2.0', task_timeout_sec=None,
    )
    apply_env(args)

    import os as _os
    assert _os.environ['AC_BASE_URL'] == 'http://127.0.0.1:8126'
    assert _os.environ['ALLOWED_USERS'] == str(FAKE_ALLOWED_USER_ID)
    assert _os.environ['TG_POLL_INTERVAL_SEC'] == '2.0'
    assert _os.environ['TG_BRIDGE_ENABLED'] == 'true'
    # None-valued args must NOT create env vars.
    assert 'TG_TARGET_AGENT' not in _os.environ
    assert 'TG_TASK_TIMEOUT_SEC' not in _os.environ


def test_run_bridge_apply_env_existing_env_wins(monkeypatch):
    """A pre-set env var is never overwritten by a CLI arg (env-wins)."""
    from types import SimpleNamespace
    from agent_cascade.telegram_bridge.run_bridge import apply_env

    monkeypatch.setenv('AC_BASE_URL', 'http://127.0.0.1:9999')
    monkeypatch.setenv('TG_BRIDGE_ENABLED', 'false')  # explicit off must be respected

    args = SimpleNamespace(
        base_url='http://127.0.0.1:8126', allowed_users='1',
        target_agent=None, poll_interval_sec=None, task_timeout_sec=None,
    )
    apply_env(args)

    import os as _os
    assert _os.environ['AC_BASE_URL'] == 'http://127.0.0.1:9999'   # env wins over CLI
    assert _os.environ['TG_BRIDGE_ENABLED'] == 'false'             # explicit off not clobbered


def test_run_bridge_apply_env_respects_explicit_empty_string(monkeypatch):
    """An explicitly-set empty-string env var is still 'set', so a CLI arg must not clobber it."""
    from types import SimpleNamespace
    from agent_cascade.telegram_bridge.run_bridge import apply_env

    # Explicitly set (to the empty string) — this is a deliberate, if broken, value.
    monkeypatch.setenv('AC_BASE_URL', '')
    monkeypatch.setenv('TG_BRIDGE_ENABLED', '')

    args = SimpleNamespace(
        base_url='http://127.0.0.1:8126', allowed_users=None,
        target_agent=None, poll_interval_sec=None, task_timeout_sec=None,
    )
    apply_env(args)

    import os as _os
    # Empty string is an existing value -> must NOT be overwritten by the CLI arg.
    assert _os.environ['AC_BASE_URL'] == ''
    # Explicitly-set (even empty) TG_BRIDGE_ENABLED must not be force-enabled.
    assert _os.environ['TG_BRIDGE_ENABLED'] == ''


def test_load_config_target_agent_defaults_to_empty_for_root(monkeypatch):
    """Regression: TG_TARGET_AGENT default is empty so the bridge relies on the AC
    API's root-resolution fallback (`payload.get('target') or session['session_name']`)
    instead of a hardcoded — and often wrong — agent name. The dataclass default must
    match load_config so a hand-built BridgeConfig also targets root."""
    import agent_cascade.telegram_bridge.config as cfg_mod
    from agent_cascade.telegram_bridge.config import BridgeConfig
    monkeypatch.delenv('TG_TARGET_AGENT', raising=False)
    cfg = cfg_mod.load_config()
    assert cfg.target_agent == ''
    assert BridgeConfig().target_agent == ''


def test_load_config_target_agent_env_override(monkeypatch):
    """TG_TARGET_AGENT remains an opt-in override to a specific agent name."""
    import agent_cascade.telegram_bridge.config as cfg_mod
    monkeypatch.setenv('TG_TARGET_AGENT', 'worker7')
    cfg = cfg_mod.load_config()
    assert cfg.target_agent == 'worker7'


def test_run_bridge_parser_defaults_and_flags():
    """The parser exposes all documented flags with correct dest names."""
    from agent_cascade.telegram_bridge.run_bridge import _build_parser

    p = _build_parser()
    args = p.parse_args(['--base-url', 'http://x:1', '--allowed-users', '42'])
    assert args.base_url == 'http://x:1'
    assert args.allowed_users == '42'
    assert args.target_agent is None
    assert args.poll_interval_sec is None
    assert args.task_timeout_sec is None


def test_load_config_resolves_allowed_users_from_secrets_when_env_absent(monkeypatch):
    """Regression (supervisor path): when the AC-owned supervisor spawns the child,
    it does NOT put ALLOWED_USERS in the child env. load_config() must therefore
    resolve the allowlist from config/secrets.json (key 'telegram_allowed_users'),
    exactly like the bot token — otherwise the child exits 2 (empty allowlist) and
    the UI toggle can never start the bridge.
    """
    import agent_cascade.telegram_bridge.config as cfg_mod

    # Ensure the env fallback is absent so only the secrets.json path can supply it.
    monkeypatch.delenv('ALLOWED_USERS', raising=False)

    fake_secrets = {'telegram_allowed_users': str(FAKE_ALLOWED_USER_ID)}
    try:
        from config import secrets_loader as _sl
        real_get_secret = _sl.get_secret
        monkeypatch.setattr(_sl, 'get_secret', lambda k: fake_secrets.get(k))
        cfg = cfg_mod.load_config()
        assert cfg.allowed_users == [FAKE_ALLOWED_USER_ID]
    finally:
        try:
            from config import secrets_loader as _sl2
            monkeypatch.setattr(_sl2, 'get_secret', real_get_secret)
        except Exception:
            pass


def test_load_config_allowed_users_secrets_wins_over_env(monkeypatch):
    """Precedence matches the bot-token pattern: config/secrets.json is the
    authoritative store and wins when it has a value; env ALLOWED_USERS is only a
    fallback (e.g. for ad-hoc manual launches outside the repo)."""
    import agent_cascade.telegram_bridge.config as cfg_mod

    monkeypatch.setenv('ALLOWED_USERS', str(FAKE_STRANGER_USER_ID))
    try:
        from config import secrets_loader as _sl
        real_get_secret = _sl.get_secret
        # secrets.json has the allowed id; env has a different (stranger) id.
        monkeypatch.setattr(_sl, 'get_secret', lambda k: {'telegram_allowed_users': str(FAKE_ALLOWED_USER_ID)}.get(k))
        cfg = cfg_mod.load_config()
        # secrets.json value wins.
        assert cfg.allowed_users == [FAKE_ALLOWED_USER_ID]
    finally:
        try:
            from config import secrets_loader as _sl2
            monkeypatch.setattr(_sl2, 'get_secret', real_get_secret)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 8. Phase 2 — slash-command dispatcher (extensible COMMANDS registry)
# ---------------------------------------------------------------------------

def _cmd_ac(**overrides):
    """A mock ACClient whose high-level methods are AsyncMocks (awaitable, like the
    real client) returning {} by default. Production code that awaits them works
    unchanged; call counts/args are assertable on each method.
    """
    ac = MagicMock()
    for m in ('inject_message', 'reset', 'approve', 'reject', 'stop', 'restart',
              'set_auto_security', 'set_afk', 'set_effort', 'restore_session', 'save_kv', 'load_kv'):
        setattr(ac, m, AsyncMock(return_value={}))
    # ensure_token is async and returns (token, shared_secret).
    ac.ensure_token = AsyncMock(return_value=('tok_test', b'secret'))
    for k, v in overrides.items():
        setattr(ac, k, v)
    return ac


def _cmd_context(text, user_id=FAKE_ALLOWED_USER_ID, ac=None):
    """Build (update, context) for a command test with a capturing bot."""
    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[FAKE_ALLOWED_USER_ID])
    if ac is None:
        ac = _cmd_ac()
    sent_texts = []

    async def _capture(**kwargs):
        sent_texts.append(kwargs['text'])
        return None

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=_capture)
    update = _make_update(user_id=user_id, text=text)
    return update, context, ac, sent_texts


def test_parse_command_shapes():
    assert parse_command('/stop') == ('stop', '')
    assert parse_command('/afk on 300') == ('afk', 'on 300')
    assert parse_command('/help') == ('help', '')
    assert parse_command('/?') == ('help', '')          # alias
    assert parse_command('/STOP Now') == ('stop', 'Now')  # case-insensitive name
    assert parse_command('/cmd@MyBot arg') == ('cmd', 'arg')  # bot mention stripped
    assert parse_command('plain text') is None
    assert parse_command('') is None


def test_registry_contains_v1_command_set():
    expected = {'new', 'status', 'yes', 'no', 'stop', 'restart',
                'afk', 'security', 'restore', 'help',
                # Added by the manual Save/Load KV buttons (todo #109).
                'savekv', 'loadkv',
                # Added by the BUG_0323 S5 stack-swap surface (both gated off-path).
                'snapshot', 'stack',
                # Added by BUG_0412 (effort notch from Telegram).
                'effort',
                # Added by BUG_0377 (job system /quick command).
                'quick'}
    assert set(COMMANDS) == expected
    # Every handler has a non-empty description (used by /help).
    for name, cmd in COMMANDS.items():
        assert cmd.name == name
        assert cmd.description.strip()


@pytest.mark.parametrize('text,method,expected', [
    ('/new', 'reset', call()),
    ('/stop', 'stop', call()),
    ('/restart', 'restart', call()),
    ('/security on', 'set_auto_security', call(True)),
    ('/security off', 'set_auto_security', call(False)),
    # /afk no longer sends timeout_seconds — the time-based approval timeout is a
    # separate feature. A legacy '/afk on 300' still parses and simply ignores the extra token.
    ('/afk on 300', 'set_afk', call(True)),
    ('/afk off', 'set_afk', call(False)),
    ('/restore mysession', 'restore_session', call('mysession')),
    ('/savekv', 'save_kv', call(None)),
    ('/savekv agent-2', 'save_kv', call('agent-2')),
    ('/loadkv', 'load_kv', call(None)),
    ('/loadkv agent-2', 'load_kv', call('agent-2')),
    ('/effort high', 'set_effort', call('high')),
])
def test_command_calls_right_client_method(text, method, expected):
    """Each registered command routes to the correct ACClient method with right args."""
    update, context, ac, sent = _cmd_context(text)
    _run(on_message(update, context))

    getattr(ac, method).assert_called_once_with(*expected.args, **expected.kwargs)
    # The reply was actually sent back to Telegram.
    assert len(sent) == 1
    # Critical guarantee: system commands NEVER reach the agent.
    ac.inject_message.assert_not_called()


def test_command_new_replies_confirmation():
    update, context, ac, sent = _cmd_context('/new')
    _run(on_message(update, context))
    ac.reset.assert_called_once()
    assert 'New session' in sent[0]
    ac.inject_message.assert_not_called()


def test_command_status_lists_pending_approvals():
    status_payload = {
        'generating': True, 'active_agent': 'Maine', 'agents': [],
        'active_stack': [], 'instance_halted': False,
        'pending_approvals': [
            {'request_id': 'abc123', 'agent_name': 'worker1', 'tool_name': 'shell_cmd',
             'description': 'run build'},
        ],
    }
    ac = _cmd_ac(get_status=AsyncMock(return_value=status_payload))
    update, context, ac, sent = _cmd_context('/status', ac=ac)
    _run(on_message(update, context))

    # get_status was called with the (mocked) token and its coroutine was awaited.
    assert ac.get_status.call_count == 1
    assert ac.get_status.call_args.args == ('tok_test',)
    assert 'Generating' in sent[0]
    assert 'shell_cmd' in sent[0] and 'abc123' in sent[0]
    ac.inject_message.assert_not_called()


def test_command_yes_approves_first_pending():
    status_payload = {'generating': True, 'pending_approvals': [
        {'request_id': 'rid_1', 'tool_name': 'shell_cmd'},
        {'request_id': 'rid_2', 'tool_name': 'write_file'},
    ]}

    async def _approve(rid):
        assert rid == 'rid_1'
        return {'status': 'ok', 'result': 'Approved: rid_1'}

    ac = _cmd_ac(get_status=AsyncMock(return_value=status_payload),
                 approve=AsyncMock(side_effect=_approve))
    update, context, ac, sent = _cmd_context('/yes', ac=ac)
    _run(on_message(update, context))

    ac.approve.assert_called_once_with('rid_1')
    assert 'Approved' in sent[0] and 'shell_cmd' in sent[0]
    ac.inject_message.assert_not_called()


def test_command_yes_matches_arg_request_id():
    status_payload = {'pending_approvals': [
        {'request_id': 'rid_1', 'tool_name': 'shell_cmd'},
        {'request_id': 'rid_2', 'tool_name': 'write_file'},
    ]}
    ac = _cmd_ac(get_status=AsyncMock(return_value=status_payload))
    update, context, ac, sent = _cmd_context('/yes rid_2', ac=ac)
    _run(on_message(update, context))

    ac.approve.assert_called_once_with('rid_2')
    assert 'write_file' in sent[0]


def test_command_no_rejects_first_pending():
    status_payload = {'pending_approvals': [
        {'request_id': 'rid_9', 'tool_name': 'delete_file'},
    ]}

    async def _reject(rid, reason='Rejected by user'):
        assert rid == 'rid_9'
        return {'status': 'ok', 'result': 'Rejected: rid_9'}

    ac = _cmd_ac(get_status=AsyncMock(return_value=status_payload),
                 reject=AsyncMock(side_effect=_reject))
    update, context, ac, sent = _cmd_context('/no', ac=ac)
    _run(on_message(update, context))

    ac.reject.assert_called_once()
    assert 'Rejected' in sent[0] and 'delete_file' in sent[0]
    ac.inject_message.assert_not_called()


def test_command_yes_nothing_pending_is_benign():
    ac = _cmd_ac(get_status=AsyncMock(return_value={'pending_approvals': []}))
    update, context, ac, sent = _cmd_context('/yes', ac=ac)
    _run(on_message(update, context))

    assert 'Nothing pending' in sent[0]
    ac.approve.assert_not_called()
    ac.inject_message.assert_not_called()


def test_command_yes_already_resolved_is_benign_noop():
    """A race with the UI can make the approval resolve between status and approve;
    the handler must not crash or report failure."""
    status_payload = {'pending_approvals': [
        {'request_id': 'rid_x', 'tool_name': 'shell_cmd'},
    ]}

    async def _approve(rid):
        return {'status': 'ok',
                'result': "ERROR: Request 'rid_x' not found or already resolved."}

    ac = _cmd_ac(get_status=AsyncMock(return_value=status_payload),
                 approve=AsyncMock(side_effect=_approve))
    update, context, ac, sent = _cmd_context('/yes', ac=ac)
    _run(on_message(update, context))

    assert 'Already resolved' in sent[0]
    ac.inject_message.assert_not_called()


def test_command_ac_error_replies_failure_without_crash():
    """An ACError from a command call becomes a short failure reply, not an exception."""
    async def _boom():
        raise ACError('AC /api/stop failed (503): Agent pool not initialized')

    ac = _cmd_ac(stop=AsyncMock(side_effect=_boom))
    update, context, ac, sent = _cmd_context('/stop', ac=ac)
    _run(on_message(update, context))

    assert len(sent) == 1
    assert 'failed' in sent[0].lower() or '⚠️' in sent[0]
    ac.inject_message.assert_not_called()


def test_unknown_command_forwarded_to_agent_without_unknown_reply():
    """/frobulate xyz is unregistered -> forwarded to the agent (inject_message
    called with the ORIGINAL text), and no "Unknown command" reply is sent."""
    update, context, ac, sent = _cmd_context('/frobulate xyz')

    async def go():
        await on_message(update, context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())

    ac.inject_message.assert_called_once()
    assert ac.inject_message.call_args.args[0] == '/frobulate xyz'
    # Only the "Started" ack is sent — never an unknown-command reply.
    for text in sent:
        assert 'Unknown command' not in text


def test_help_lists_all_registered_commands():
    update, context, ac, sent = _cmd_context('/help')
    _run(on_message(update, context))

    assert len(sent) == 1
    for name in COMMANDS:
        assert f'/{name}' in sent[0]
    ac.inject_message.assert_not_called()


def test_help_alias_question_mark():
    update, context, ac, sent = _cmd_context('/?')
    _run(on_message(update, context))

    assert len(sent) == 1
    for name in COMMANDS:
        assert f'/{name}' in sent[0]
    ac.inject_message.assert_not_called()


def test_afk_and_security_usage_errors_reply_without_ac_call():
    # Bare /afk is NOT a usage case (it toggles — see test_cmd_afk_bare_toggles_state);
    # only a non-empty bogus token is.
    for text in ('/afk maybe', '/security', '/restore'):
        update, context, ac, sent = _cmd_context(text)
        _run(on_message(update, context))
        assert len(sent) == 1
        assert 'Usage' in sent[0]
        ac.set_afk.assert_not_called()
        ac.set_auto_security.assert_not_called()
        ac.restore_session.assert_not_called()
        ac.inject_message.assert_not_called()


def test_cmd_afk_bare_toggles_state():
    """A bare /afk (no arg) toggles the on/off state: it reads the live afk_enabled
    flag via get_state(), flips it, and preserves the stored mode (no mode sent)."""
    # Currently OFF -> toggles ON.
    ac = _cmd_ac(get_state=AsyncMock(return_value={'pool_settings': {'afk_enabled': False}}),
                 set_afk=AsyncMock(return_value={'enabled': True}))
    update, context, ac, sent = _cmd_context('/afk', ac=ac)
    _run(on_message(update, context))
    ac.set_afk.assert_awaited_once_with(True)   # flipped on, single positional, no mode
    assert len(sent) == 1
    assert 'AFK on' in sent[0]
    ac.inject_message.assert_not_called()

    # Currently ON -> toggles OFF.
    ac2 = _cmd_ac(get_state=AsyncMock(return_value={'pool_settings': {'afk_enabled': True}}),
                  set_afk=AsyncMock(return_value={'enabled': False}))
    update2, context2, ac2, sent2 = _cmd_context('/afk', ac=ac2)
    _run(on_message(update2, context2))
    ac2.set_afk.assert_awaited_once_with(False)  # flipped off, single positional, no mode
    assert len(sent2) == 1
    assert 'AFK off' in sent2[0]
    ac2.inject_message.assert_not_called()


def test_cmd_afk_on_calls_set_afk_true():
    """'/afk on' toggles the server-backed AFK flag (no timeout_seconds anymore)."""
    update, context, ac, sent = _cmd_context('/afk on')
    _run(on_message(update, context))
    ac.set_afk.assert_awaited_once_with(True)
    assert len(sent) == 1


def test_cmd_afk_off_calls_set_afk_false():
    update, context, ac, sent = _cmd_context('/afk off')
    _run(on_message(update, context))
    ac.set_afk.assert_awaited_once_with(False)
    assert len(sent) == 1


def test_cmd_afk_rejects_bad_arg():
    """'/afk maybe' → usage string, set_afk never called (also covered by the
    shared usage-error loop above; kept explicit per plan §8(d) item 16)."""
    update, context, ac, sent = _cmd_context('/afk maybe')
    _run(on_message(update, context))
    assert len(sent) == 1
    assert 'Usage' in sent[0]
    ac.set_afk.assert_not_called()


def test_cmd_afk_reply_is_honest():
    """The ON reply must describe BOTH server behaviors (auto-reject AND idle
    auto-reply); the OFF reply must not repeat the historical 'unlimited' lie."""
    update, context, ac, sent = _cmd_context('/afk on')
    _run(on_message(update, context))
    assert len(sent) == 1
    on_reply = sent[0].lower()
    assert 'auto-reject' in on_reply or 'auto reject' in on_reply
    assert 'idle' in on_reply

    update2, context2, ac2, sent2 = _cmd_context('/afk off')
    _run(on_message(update2, context2))
    assert len(sent2) == 1
    off_reply = sent2[0].lower()
    assert 'unlimited' not in off_reply
    assert 'indefinitely' not in off_reply


def test_cmd_afk_ignores_legacy_seconds_token():
    """A legacy '/afk on 300' is accepted and the extra token is ignored —
    set_afk is called with just the enabled flag."""
    update, context, ac, sent = _cmd_context('/afk on 300')
    _run(on_message(update, context))
    ac.set_afk.assert_awaited_once_with(True)
    assert len(sent) == 1


def test_cmd_afk_basic_sets_mode_basic():
    """/afk basic enables AFK and sets the idle-nudge mode to 'basic' in one call."""
    ac = _cmd_ac(set_afk=AsyncMock(return_value={'status': 'ok', 'enabled': True, 'mode': 'basic'}))
    update, context, ac, sent = _cmd_context('/afk basic', ac=ac)
    _run(on_message(update, context))
    ac.set_afk.assert_awaited_once_with(True, mode='basic')
    assert len(sent) == 1
    ac.inject_message.assert_not_called()


def test_cmd_afk_admin_sets_mode_admin():
    """/afk admin enables AFK and sets the idle-nudge mode to 'admin' in one call."""
    ac = _cmd_ac(set_afk=AsyncMock(return_value={'status': 'ok', 'enabled': True, 'mode': 'admin'}))
    update, context, ac, sent = _cmd_context('/afk admin', ac=ac)
    _run(on_message(update, context))
    ac.set_afk.assert_awaited_once_with(True, mode='admin')
    assert len(sent) == 1
    ac.inject_message.assert_not_called()


def test_cmd_afk_mode_replies_name_the_mode():
    """The basic/admin replies must name the mode read back from the response
    (falling back to the requested arg if the server omits it)."""
    ac = _cmd_ac(set_afk=AsyncMock(return_value={'status': 'ok', 'enabled': True, 'mode': 'basic'}))
    update, context, ac, sent = _cmd_context('/afk basic', ac=ac)
    _run(on_message(update, context))
    assert 'basic mode' in sent[0].lower()

    ac2 = _cmd_ac(set_afk=AsyncMock(return_value={'status': 'ok', 'enabled': True, 'mode': 'admin'}))
    update2, context2, ac2, sent2 = _cmd_context('/afk admin', ac=ac2)
    _run(on_message(update2, context2))
    assert 'admin mode' in sent2[0].lower()


def test_cmd_afk_on_off_do_not_send_mode():
    """A toggle-only on/off call must NOT pass a mode kwarg, so it cannot clobber
    the stored mode (the server preserves it when mode is absent)."""
    for text, expected in (('/afk on', True), ('/afk off', False)):
        ac = _cmd_ac()
        update, context, ac, sent = _cmd_context(text, ac=ac)
        _run(on_message(update, context))
        ac.set_afk.assert_awaited_once_with(expected)  # single positional arg, no mode kwarg
        assert len(sent) == 1
        ac.inject_message.assert_not_called()


def test_cmd_afk_bogus_arg_replies_usage():
    """An unrecognized token (not on/off/basic/admin) -> usage, set_afk never called."""
    update, context, ac, sent = _cmd_context('/afk bogus')
    _run(on_message(update, context))
    assert len(sent) == 1
    assert 'Usage' in sent[0]
    ac.set_afk.assert_not_called()
    ac.inject_message.assert_not_called()


def _effort_caps():
    """Caps mirroring settings.EFFORT_* defaults, for the non-sentinel /effort tests."""
    return ({'low': 30, 'medium': 50, 'high': 100, 'ultra': None},
            {'low': 1, 'medium': 3, 'high': 7, 'ultra': None})


def test_cmd_effort_valid_notch_replies_caps():
    """/effort high applies via set_effort and replies with caps read from the snapshot."""
    tc, nc = _effort_caps()
    ac = _cmd_ac(
        set_effort=AsyncMock(return_value={'revision': 2,
                                           'applied': {'effort_level': 'high'}, 'rejected': {}}),
        get_state=AsyncMock(return_value={'pool_settings': {
            'effort_level': 'high', 'effort_turn_caps': tc, 'effort_nested_caps': nc}}))
    update, context, ac, sent = _cmd_context('/effort high', ac=ac)
    _run(on_message(update, context))
    ac.set_effort.assert_awaited_once_with('high')
    assert len(sent) == 1
    reply = sent[0]
    assert 'High' in reply
    assert '100 turns' in reply
    assert '7 sub' in reply
    assert 'budgeting on' in reply
    ac.inject_message.assert_not_called()


def test_cmd_effort_ultra_replies_no_cap_budgeting_off():
    """'/effort ultra' pins the ultra-specific format: 'no cap' and 'budgeting off'.

    Guards R4 (terminology trap): the DISPLAY label is ultra→off/else→on (web_ui/app.js:475),
    NOT the inverted effort_budgeting_forced_off flag. If the label is ever flipped this reds.
    """
    tc, nc = _effort_caps()
    ac = _cmd_ac(
        set_effort=AsyncMock(return_value={'revision': 3,
                                           'applied': {'effort_level': 'ultra'}, 'rejected': {}}),
        get_state=AsyncMock(return_value={'pool_settings': {
            'effort_level': 'ultra', 'effort_turn_caps': tc, 'effort_nested_caps': nc}}))
    update, context, ac, sent = _cmd_context('/effort ultra', ac=ac)
    _run(on_message(update, context))
    ac.set_effort.assert_awaited_once_with('ultra')
    assert len(sent) == 1
    reply = sent[0].lower()
    assert 'no cap' in reply
    assert 'budgeting off' in reply
    assert 'sub' not in reply          # ultra nested cap is None → no 'N sub' segment


def test_cmd_effort_invalid_notch_replies_usage_no_client_call():
    """'/effort bogus' is rejected client-side; set_effort is NEVER called."""
    update, context, ac, sent = _cmd_context('/effort bogus')
    _run(on_message(update, context))
    assert len(sent) == 1
    assert 'Usage' in sent[0]
    ac.set_effort.assert_not_called()
    ac.inject_message.assert_not_called()


def test_cmd_effort_bare_reports_current_level_from_state():
    """Bare /effort reports the current notch + caps from get_state(), no set_effort call."""
    tc, nc = _effort_caps()
    ac = _cmd_ac(get_state=AsyncMock(return_value={'pool_settings': {
        'effort_level': 'medium', 'effort_turn_caps': tc, 'effort_nested_caps': nc}}))
    update, context, ac, sent = _cmd_context('/effort', ac=ac)
    _run(on_message(update, context))
    ac.set_effort.assert_not_called()
    assert len(sent) == 1
    reply = sent[0]
    assert 'Medium' in reply
    assert '50 turns' in reply
    assert '3 sub' in reply
    assert 'budgeting on' in reply


def test_cmd_effort_caps_follow_state_not_hardcoded():
    """Single-source-of-truth proof: reply renders SENTINEL caps from the snapshot,
    distinct from the settings.EFFORT_* defaults — proving the reply follows the server,
    not a transcription baked into commands.py. (Discipline from
    effort-caps-sidebar-description.md.)"""
    sentinel_tc = {'low': 11, 'medium': 22, 'high': 999, 'ultra': None}
    sentinel_nc = {'low': 5, 'medium': 6, 'high': 42, 'ultra': None}
    ac = _cmd_ac(
        set_effort=AsyncMock(return_value={'revision': 4,
                                           'applied': {'effort_level': 'high'}, 'rejected': {}}),
        get_state=AsyncMock(return_value={'pool_settings': {
            'effort_level': 'high', 'effort_turn_caps': sentinel_tc,
            'effort_nested_caps': sentinel_nc}}))
    update, context, ac, sent = _cmd_context('/effort high', ac=ac)
    _run(on_message(update, context))
    assert len(sent) == 1
    reply = sent[0]
    assert '999 turns' in reply   # sentinel turn cap, NOT the default 100
    assert '42 sub' in reply      # sentinel nested cap, NOT the default 7


def test_cmd_effort_server_reject_replies_honest_failure():
    """When the server rejects (applied=={}), the reply is an honest warning — not a fake success."""
    ac = _cmd_ac(set_effort=AsyncMock(return_value={'applied': {},
                                                    'rejected': {'effort_level': 'invalid'}}))
    update, context, ac, sent = _cmd_context('/effort high', ac=ac)
    _run(on_message(update, context))
    assert len(sent) == 1
    assert sent[0].startswith('⚠️')
    assert 'invalid' in sent[0]
    ac.inject_message.assert_not_called()


def test_cmd_effort_empty_applied_uses_default_mock():
    """The default _cmd_ac (set_effort -> AsyncMock(return_value={})) yields an empty
    'applied' and surfaces the honest 'server did not apply' fallback.

    This is the guard that pins set_effort being in the _cmd_ac AsyncMock tuple: without
    it, ac.set_effort is a bare (non-awaitable) MagicMock; awaiting it raises TypeError,
    which dispatch_command turns into a generic '⚠️ … hit an unexpected error.' reply, so
    the specific fallback text never appears and this reds.
    """
    update, context, ac, sent = _cmd_context('/effort high')  # default mock, no overrides
    _run(on_message(update, context))
    assert len(sent) == 1
    assert sent[0].startswith('⚠️')
    assert 'server did not apply the change' in sent[0]
    ac.inject_message.assert_not_called()


def test_kv_commands_surface_server_message_verbatim():
    """Telegram adds NO capability UI of its own — the structured kv_state ``message``
    from the REST response is relayed as the reply (success AND refusal paths), so the
    wording can never drift between the Web UI and the bridge."""
    cases = [
        ('/savekv', 'save_kv',
         {'status': 'ok', 'action': 'save', 'instance_name': 'Maine', 'reason': '',
          'message': 'KV state saved'}),
        ('/loadkv agent-2', 'load_kv',
         {'status': 'failed', 'action': 'load', 'instance_name': 'agent-2',
          'reason': 'busy', 'message': 'Another agent (worker1) currently holds this endpoint'}),
    ]
    for text, method, payload in cases:
        ac = _cmd_ac(**{method: AsyncMock(return_value=payload)})
        update, context, ac, sent = _cmd_context(text, ac=ac)
        _run(on_message(update, context))
        getattr(ac, method).assert_awaited_once()
        assert len(sent) == 1
        assert payload['message'] in sent[0], \
            f"the server's message must be surfaced verbatim: {sent}"
        ac.inject_message.assert_not_called()


def test_non_command_slash_text_falls_through_to_inject():
    """Regression: unregistered '/...' text falls through to inject_message with
    the original text (no "Unknown command" reply)."""
    update, context, ac, sent = _cmd_context('/not-a-command please')

    async def go():
        await on_message(update, context)
        for t in list(context.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())
    ac.inject_message.assert_called_once()
    assert ac.inject_message.call_args.args[0] == '/not-a-command please'
    for text in sent:
        assert 'Unknown command' not in text

    # Plain (non-slash) text still goes through the inject path.
    update2, context2, ac2, sent2 = _cmd_context('do the thing')

    async def _inject(text, target=None):
        return {'status': 'success', 'queued': True, 'target': target or 'Maine'}
    ac2.inject_message = MagicMock(side_effect=_inject)
    context2.bot_data['ac_client'] = ac2

    async def go():
        await on_message(update2, context2)
        for t in list(context2.bot_data.get('waiters', ()) or ()):
            try:
                await asyncio.wait_for(t, timeout=1.0)
            except (asyncio.TimeoutError, Exception):
                pass

    _run(go())
    ac2.inject_message.assert_called_once()


def test_allowlist_gate_still_applies_to_commands():
    """A non-allowlisted user's /stop is ignored: no AC call, no reply."""
    update, context, ac, sent = _cmd_context('/stop', user_id=FAKE_STRANGER_USER_ID)
    _run(on_message(update, context))

    ac.inject_message.assert_not_called()
    ac.stop.assert_not_called()
    context.bot.send_message.assert_not_called()


def test_every_registered_command_never_injects():
    """Parametrized guarantee: for EVERY command in the registry, on_message never
    calls ac.inject_message (system commands must not reach the agent/logs)."""
    texts = {
        'new': '/new', 'status': '/status', 'yes': '/yes', 'no': '/no',
        'stop': '/stop', 'restart': '/restart', 'help': '/help', '?': '/?',
        'afk': '/afk on 300', 'security': '/security off', 'restore': '/restore s1',
        'savekv': '/savekv', 'loadkv': '/loadkv agent-2',
    }
    for name, text in texts.items():
        update, context, ac, sent = _cmd_context(text)
        _run(on_message(update, context))
        try:
            ac.inject_message.assert_not_called()
        except AssertionError:
            raise AssertionError(f'/{name} must not call inject_message')
        assert len(sent) >= 1, f'/{name} should reply'


def test_build_application_routes_commands_to_on_message():
    """CRITICAL: /stop must reach on_message through the registered PTB handler.

    Uses a real telegram.Update (PTB 22.x check_update requires isinstance Update).
    The message carries a bot_command entity so it is a genuine COMMAND update —
    under the pre-Phase 2 filter (filters.TEXT & ~filters.COMMAND) this exact
    update would NOT match, which is why that assertion is non-vacuous.
    """
    from telegram import Chat, Message, MessageEntity, Update
    from agent_cascade.telegram_bridge.bot import build_application

    cfg = BridgeConfig(enabled=True, bot_token='fake-token', allowed_users=[1])
    ac = MagicMock()
    app = build_application(cfg, ac)

    handler = None
    for h in app.handlers[0]:  # MessageHandler group
        if h.callback is on_message:
            handler = h
            break
    assert handler is not None, 'on_message must be registered'

    update = Update(
        update_id=1,
        message=Message(
            message_id=1, date='2026-09-24T00:00:00',
            chat=Chat(id=1, type='private'), text='/stop',
            entities=[MessageEntity(type='bot_command', offset=0, length=5)],
        ),
    )
    match = handler.check_update(update)
    assert match is not None, 'the registered filter must route /stop to on_message'

    # Sanity: the old (pre-Phase 2) filter combo WOULD have excluded this update.
    from telegram.ext import filters
    old_filter = filters.TEXT & ~filters.COMMAND
    assert not old_filter.check_update(update), 'test is vacuous if the old filter also matched'


def test_build_application_registers_polling_error_handler():
    """A polling error handler must be registered so transient network errors (e.g. a
    502 from Telegram's edge) log one quiet line instead of PTB's default WARNING +
    full traceback ('No error handlers are registered')."""
    from agent_cascade.telegram_bridge.bot import build_application, on_polling_error

    cfg = BridgeConfig(enabled=True, bot_token='fake-token', allowed_users=[1])
    app = build_application(cfg, MagicMock())

    assert on_polling_error in app.error_handlers, (
        'build_application must register on_polling_error via add_error_handler'
    )


def test_on_polling_error_swallows_transient_network_error(caplog):
    """A transient NetworkError is swallowed (no raise) and logged at DEBUG — the
    self-healed-by-PTB-retry case. This is the exact 502 'Bad Gateway' from the log."""
    import logging
    from telegram.error import NetworkError
    from agent_cascade.telegram_bridge.bot import on_polling_error

    ctx = MagicMock()
    ctx.error = NetworkError('Bad Gateway')

    with caplog.at_level(logging.DEBUG):
        result = _run(on_polling_error(None, ctx))   # must NOT raise

    assert result is None
    assert any(
        'transient error' in rec.message and rec.levelno == logging.DEBUG
        for rec in caplog.records
    ), 'transient network error should be logged at DEBUG, not WARNING+traceback'


def test_on_polling_error_logs_non_network_at_warning(caplog):
    """A non-transient polling error is still surfaced (WARNING) — we only quiet the
    transient class PTB already retries."""
    import logging
    from agent_cascade.telegram_bridge.bot import on_polling_error

    ctx = MagicMock()
    ctx.error = ValueError('something unexpected')

    with caplog.at_level(logging.WARNING):
        _run(on_polling_error(None, ctx))   # must NOT raise

    assert any(
        'polling error' in rec.message and rec.levelno == logging.WARNING
        for rec in caplog.records
    )


# ---------------------------------------------------------------------------
# _token_post must send the session token as a QUERY param (the Phase 1 command
# endpoints read `token` from the query string, not the JSON body). This test
# exercises the REAL _token_post against a faithful mock server — the dispatcher
# tests above use AsyncMock for ACClient and therefore never cover this. A
# body-only token would 401 here, catching that regression class.
# ---------------------------------------------------------------------------

def test_token_post_sends_token_as_query_param():
    mock = _MockACServer()
    client = _make_client(mock)

    async def _go():
        await client.open()
        # stop() -> _token_post('/api/stop', {}) must authenticate via query token.
        res = await client.stop()
        assert res['status'] == 'ok'
        # A body-carrying endpoint too (auto_security) to cover the json=body path.
        res2 = await client.set_auto_security(True)
        assert res2['status'] == 'ok'

    _run(_go())
    assert mock.command_calls == ['/api/stop', '/api/auto_security']


def test_token_post_body_only_token_would_401():
    """Guard: if a client sent the token ONLY in the body (not query), it 401s.

    This documents WHY the query-param convention matters — the mock rejects a
    request whose token is absent from the query string, exactly like the real
    api_server.py endpoints do.
    """
    mock = _MockACServer()
    client = _make_client(mock)

    async def _go():
        await client.open()
        token = (await client.ensure_token())[0]
        # Deliberately send the token in the body only — must be rejected.
        resp = await client._request('POST', '/api/stop', json={'session_token': token})
        assert resp.status_code == 401, 'body-only token must NOT authenticate'

    _run(_go())


def test_set_effort_is_open_no_token():
    """set_effort PATCHes the OPEN /api/settings endpoint: no handshake, no token param.

    The negative mirror of test_token_post_body_only_token_would_401 — here the ABSENCE of a
    token is correct. Proves set_effort is a plain _request, not a _token_post.
    """
    mock = _MockACServer()
    client = _make_client(mock)

    async def _go():
        await client.open()
        res = await client.set_effort('high')
        assert res['applied'] == {'effort_level': 'high'}

    _run(_go())
    # The open endpoint saw the body verbatim...
    assert mock.settings_patches == [{'effort_level': 'high'}]
    # ...and no handshake happened (a token-auth client would have created a session).
    assert mock.sessions == {}
    # The request carried no token query param.
    assert mock.settings_params == [{}]
    assert 'token' not in mock.settings_params[0]


# ---------------------------------------------------------------------------
# 9. Phase 4 (a) — END-TO-END hermetic integration: real on_message -> command
# dispatcher -> REAL ACClient HTTP layer -> fake AC server (_MockACServer via
# httpx.MockTransport). No live Telegram, no live AC, no subprocess.
#
# This is the test that proves the whole receiving path together in one shot:
# a genuine PTB Update drives bot.on_message (auth gate included), which either
# dispatches a system command through commands.dispatch_command into the REAL
# ACClient's _token_post (query-param token, real handshake) — and returns
# WITHOUT injecting — or falls through to ac.inject_message for plain text.
# The section-8 dispatcher tests use an AsyncMock ACClient and therefore never
# exercise the real HTTP layer; this one does.
# ---------------------------------------------------------------------------

def _tg_update(user_id: int, text: str, chat_id: int = 100) -> 'Update':
    """Build a REAL telegram.Update (PTB 22.x) with an allowed-list user.

    Carries the entity Telegram always attaches to slash commands — without it
    filters.COMMAND would not match and any filter-level assertion is vacuous
    (see test_build_application_routes_commands_to_on_message).

    Each update gets a UNIQUE update_id/message_id: on_message now dedups inbound
    events by those ids (tg-dup-delivery plan §4.1), so reusing id=1 across tests
    would make every second update in the suite look like a redelivery and get dropped.
    """
    from telegram import Chat, Message, MessageEntity, Update, User

    _tg_update._n = getattr(_tg_update, '_n', 0) + 1
    uid = _tg_update._n
    entities = None
    if text.startswith('/'):
        word = text[1:].split(' ', 1)[0]   # command word incl. any @bot mention
        entities = [MessageEntity(type='bot_command', offset=0, length=len(word))]
    return Update(
        update_id=uid,
        message=Message(
            message_id=uid, date='2026-09-24T00:00:00',
            chat=Chat(id=chat_id, type='private'), text=text,
            from_user=User(id=user_id, is_bot=False, first_name='tester'),
            entities=entities,
        ),
    )


def _e2e_context(ac: ACClient):
    """Build (context, sent_texts) wiring a REAL BridgeConfig + real ACClient into
    the bot_data shape on_message expects, with a capturing mock Telegram bot."""
    cfg = BridgeConfig(enabled=True, bot_token='fake-token',
                       allowed_users=[FAKE_ALLOWED_USER_ID],
                       target_agent='Maine')
    sent_texts: List[str] = []

    async def _capture(**kwargs):
        sent_texts.append(kwargs['text'])
        return None

    context = MagicMock()
    context.bot_data = {'config': cfg, 'ac_client': ac}
    context.bot.send_message = MagicMock(side_effect=_capture)
    return context, sent_texts


async def _drain_waiters(context) -> None:
    """Await the fire-and-forget waiter tasks on_message spawns, so none leak out
    of the event loop (and their real HTTP polls hit the fake server, not a live AC)."""
    for t in list(context.bot_data.get('waiters', ()) or ()):
        try:
            await asyncio.wait_for(t, timeout=2.0)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - waiter outcome is asserted separately
            pass


def test_e2e_stop_command_hits_api_stop_and_never_injects():
    """/stop end-to-end: real on_message -> dispatcher -> REAL ACClient HTTP -> fake AC.

    Proves the core Phase 4 guarantee through the real HTTP layer: the fake AC
    server receives an authenticated POST /api/stop (token as query param), and
    ac.inject_message is NEVER called — system commands never reach the agent/logs.
    """
    mock = _MockACServer()
    client = _make_client(mock)   # REAL ACClient on the fake transport
    context, sent_texts = _e2e_context(client)

    async def go():
        await client.open()
        update = _tg_update(FAKE_ALLOWED_USER_ID, '/stop')
        await on_message(update, context)
        await _drain_waiters(context)
        await client.close()

    _run(go())

    # The real HTTP layer delivered the command to the right endpoint...
    assert mock.command_calls == ['/api/stop']
    # ...and it authenticated: the mock only returns 200 when a VALID token is in
    # the query string (a missing/body-only token would have surfaced as an ACError
    # reply, not this success path).
    assert sent_texts == ['🛑 Stopped the current agent']
    # Core guarantee: NOTHING reached the agent — no encrypted /api/message at all.
    assert mock.injected == []
    # The dispatcher returned early, so no waiter was ever spawned either.
    assert context.bot_data.get('waiters') in (None, set())


def test_e2e_normal_text_injects_through_real_http():
    """Plain text end-to-end: real on_message -> REAL ACClient.inject_message -> fake AC.

    The encrypted payload is decrypted server-side by the mock and must equal the
    exact {target, text} that flowed through — proving the inject path (not just
    'no exception') over the real HTTP layer.
    """
    mock = _MockACServer()
    client = _make_client(mock)
    context, sent_texts = _e2e_context(client)

    async def go():
        await client.open()
        update = _tg_update(FAKE_ALLOWED_USER_ID, 'run the integration build')
        await on_message(update, context)
        await _drain_waiters(context)
        await client.close()

    _run(go())

    # The inject path was taken: exactly one decrypted payload reached the agent.
    assert mock.injected == [{'target': 'Maine', 'text': 'run the integration build'}]
    # No command endpoint was hit for plain text.
    assert mock.command_calls == []
    # Ack reply went out, and the waiter polled the real (fake) AC status endpoint.
    assert sent_texts[0].startswith('🏃 Started → Maine')
    assert mock.status_calls >= 1


def test_e2e_status_command_routes_to_api_status_not_inject():
    """/status end-to-end: dispatcher -> REAL ACClient.get_status (query token) -> fake AC.

    Shows the dispatcher routes different commands to different endpoints through
    the real HTTP layer, and that /status — like every system command — never
    injects into the agent.
    """
    mock = _MockACServer()
    client = _make_client(mock)
    context, sent_texts = _e2e_context(client)

    async def go():
        await client.open()
        update = _tg_update(FAKE_ALLOWED_USER_ID, '/status')
        await on_message(update, context)
        await _drain_waiters(context)
        await client.close()

    _run(go())

    # /status is served by the token-auth GET /api/status (not a command endpoint).
    assert mock.status_calls == 1
    assert mock.command_calls == []
    assert 'Idle' in sent_texts[0] and 'No pending approvals' in sent_texts[0]
    # Never reached the agent.
    assert mock.injected == []


# ---------------------------------------------------------------------------
# 8. BUG_0016: retry-with-reconnect for stale connections after idle
# ---------------------------------------------------------------------------

def test_send_one_retries_on_network_error_then_succeeds(monkeypatch):
    """A transient NetworkError (stale connection) is retried with backoff, then succeeds."""
    from telegram.error import NetworkError
    from agent_cascade.telegram_bridge import bot as bot_mod
    monkeypatch.setattr(bot_mod, 'TG_SEND_RETRY_BACKOFF_BASE_SEC', 0.0)
    monkeypatch.setattr(bot_mod, 'TG_SEND_RETRY_BACKOFF_CAP_SEC', 0.0)

    bot = MagicMock()
    n = {'c': 0}
    async def _flaky(**kwargs):
        n['c'] += 1
        if n['c'] == 1:
            raise NetworkError('stale connection')
        return None
    bot.send_message.side_effect = _flaky

    _run(_safe_send(bot, chat_id=7, text='hi'))
    assert n['c'] == 2   # failed once (NetworkError), retried, succeeded


def test_send_one_retries_on_timed_out(monkeypatch):
    """TimedOut is a subclass of NetworkError -> must be retried like NetworkError."""
    from telegram.error import TimedOut
    from agent_cascade.telegram_bridge import bot as bot_mod
    monkeypatch.setattr(bot_mod, 'TG_SEND_RETRY_BACKOFF_BASE_SEC', 0.0)
    monkeypatch.setattr(bot_mod, 'TG_SEND_RETRY_BACKOFF_CAP_SEC', 0.0)

    bot = MagicMock()
    n = {'c': 0}
    async def _flaky(**kwargs):
        n['c'] += 1
        if n['c'] == 1:
            raise TimedOut('timed out')
        return None
    bot.send_message.side_effect = _flaky

    _run(_safe_send(bot, chat_id=7, text='hi'))
    assert n['c'] == 2


def test_send_one_gives_up_after_bounded_network_retries(monkeypatch):
    """A persistently-dead connection gives up after exactly the bounded attempts."""
    from telegram.error import NetworkError
    from agent_cascade.telegram_bridge import bot as bot_mod
    monkeypatch.setattr(bot_mod, 'TG_SEND_RETRY_BACKOFF_BASE_SEC', 0.0)
    monkeypatch.setattr(bot_mod, 'TG_SEND_RETRY_BACKOFF_CAP_SEC', 0.0)

    bot = MagicMock()
    n = {'c': 0}
    async def _always_fail(**kwargs):
        n['c'] += 1
        raise NetworkError('dead connection')
    bot.send_message.side_effect = _always_fail

    # E3 made _safe_send swallow send errors (log + return); the bounded-retry/re-raise contract
    # now lives in _send_one, which is what these two tests exercise directly.
    with pytest.raises(NetworkError):
        _run(_send_one(bot, chat_id=7, text='hi'))
    assert n['c'] == bot_mod._SEND_ONE_MAX_ATTEMPTS   # exactly the bound, then re-raise


def test_send_one_bad_request_re_raises_without_retry():
    """BadRequest is a NetworkError subclass but must still re-raise immediately."""
    from telegram.error import BadRequest
    bot = MagicMock()
    n = {'c': 0}
    async def _bad(**kwargs):
        n['c'] += 1
        raise BadRequest('message too long')
    bot.send_message.side_effect = _bad

    # E3 made _safe_send swallow send errors; the no-retry-on-BadRequest contract is on _send_one.
    with pytest.raises(BadRequest):
        _run(_send_one(bot, chat_id=7, text='hi'))
    assert n['c'] == 1   # no retry on BadRequest (ordering guard)


def test_run_waiter_exits_quietly_on_finished_with_no_final_send():
    """Push-model behavior: on FINISHED the waiter exits QUIETLY — it neither fetches
    /api/state nor sends the final answer, so there is no "couldn't deliver" error notice.
    Final-answer delivery now happens once at natural end of the root run via the push
    (plans/tg-bridge-push-model_PLAN.md); the waiter only provides progress/offline notices."""
    from agent_cascade.telegram_bridge.bot import _run_waiter

    cfg = BridgeConfig(enabled=True, bot_token='t', allowed_users=[1],
                       poll_interval_sec=0.02, task_timeout_sec=5,
                       task_wait_ceiling_sec=30.0)
    mock = _MockACServer()
    mock._status_script = [False]   # AC already finished -> straight to FINISHED
    client = _make_client(mock)

    bot = MagicMock()
    sent = []
    async def _capture(**kwargs):
        sent.append(kwargs['text'])
        return None
    bot.send_message.side_effect = _capture

    async def go():
        await client.open()
        await _run_waiter(client, bot, chat_id=99, cfg=cfg)   # must NOT raise
        await client.close()

    _run(go())
    assert mock.final_text not in sent       # final reply NOT delivered by the waiter
    assert mock.state_calls == 0             # waiter did not even fetch /api/state
    assert sent == []                        # quiet exit: no progress/offline/final notice at all


def test_request_reconnects_on_transport_error_then_succeeds():
    """A transport-level failure drops the connection and retries ONCE on a fresh client."""
    calls = {'n': 0}
    def handle(request):
        calls['n'] += 1
        if calls['n'] == 1:
            raise httpx.ConnectError('stale pooled socket')
        return httpx.Response(200, json={'ok': True})
    transport = httpx.MockTransport(handle)
    client = ACClient(base_url='http://127.0.0.1:12345', transport=transport)

    async def go():
        await client.open()
        before = client._client
        resp = await client._request('GET', '/api/state')
        return resp, before, client._client

    resp, before, after = _run(go())
    assert resp.status_code == 200 and resp.json() == {'ok': True}
    assert calls['n'] == 2          # original attempt + exactly one reconnect retry
    assert after is not before       # the AsyncClient was recreated (fresh connection)


def test_request_propagates_after_one_reconnect_retry():
    """If the reconnect retry ALSO fails, the error propagates (no further retries)."""
    calls = {'n': 0}
    def handle(request):
        calls['n'] += 1
        raise httpx.ConnectError('still dead')
    transport = httpx.MockTransport(handle)
    client = ACClient(base_url='http://127.0.0.1:12345', transport=transport)

    async def go():
        await client.open()
        try:
            await client._request('GET', '/api/state')
            return 'no-raise'
        except httpx.ConnectError:
            return 'raised'

    assert _run(go()) == 'raised'
    assert calls['n'] == 2   # original + one reconnect retry, then propagate (no more)
