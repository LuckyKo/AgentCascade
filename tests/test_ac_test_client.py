"""Hermetic unit tests for the shared AC turn-driver helper
(agent_cascade/client/ac_test_client.py).

No network, no live AC server. The AC HTTP surface is faked with
``httpx.MockTransport``. Crypto uses the real ``cryptography`` library and the
mock server keeps its own X25519 keypair + per-session shared secret, so a test
proves — by decrypting the wire payload the handler actually received — that the
client performed a genuine X25519 handshake and AES-GCM-encrypted the turn,
rather than shipping an unencrypted or mis-derived body.

Run (parallel-safe; uses the repo's default addopts, i.e. -n auto — see pytest.ini):
    python -m pytest tests/test_ac_test_client.py -q
"""

import base64
import json
import sys
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Ensure top-level imports work (mirror tests/test_telegram_bridge.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.client import (  # noqa: E402
    ACTestClient,
    get_settings,
    send_turn,
)
from agent_cascade.client.ac_test_client import send_turn as _send_turn_func  # noqa: E402
from agent_cascade.telegram_bridge.ac_client import ACError  # noqa: E402


class _MockACServer:
    """In-process AC endpoints for ``httpx.MockTransport``.

    Mirrors api_server.py's crypto scheme so the client-side handshake is
    validated against a faithful server-side implementation. The ``/api/message``
    handler decrypts each incoming payload with the shared secret it derived at
    handshake and records it, so tests can assert the client encrypted the right
    thing. Response status codes for handshake/settings are overridable to
    exercise error paths.
    """

    def __init__(self, handshake_status: int = 200, settings_status: int = 200):
        self.server_private = x25519.X25519PrivateKey.generate()
        self.server_public_bytes = self.server_private.public_key().public_bytes_raw()
        self.sessions = {}          # token -> shared_secret (bytes)
        self.injected = []          # list of decrypted {target, text}
        self.settings_requests = []  # query params of each GET /api/settings (assert no token)
        self.handshake_status = handshake_status
        self.settings_status = settings_status
        self.settings_revision = 7
        self.settings_body = {'effort_level': 'medium', 'model': 'gpt'}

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
            if self.handshake_status != 200:
                return httpx.Response(self.handshake_status, json={'message': 'handshake boom'})
            data = json.loads(request.content)
            client_pub = data.get('public_key')
            if not client_pub:
                return httpx.Response(400, json={'message': 'Missing public_key'})
            shared_secret = self._server_handshake(client_pub)
            token = f'tok_{len(self.sessions)}'
            self.sessions[token] = shared_secret
            return httpx.Response(200, json={'session_token': token})

        if path == '/api/message':
            data = json.loads(request.content)
            token = data.get('session_token')
            secret = self.sessions.get(token)
            if secret is None:
                return httpx.Response(401, json={'message': 'Invalid or expired session token'})
            try:
                plain = AESGCM(secret).decrypt(
                    base64.b64decode(data['nonce']),
                    base64.b64decode(data['payload']),
                    None,
                )
                payload = json.loads(plain.decode('utf-8'))
            except Exception as e:  # noqa: BLE001 - surface as AC's 400
                return httpx.Response(400, json={'message': f'Decryption failed: {e}'})
            self.injected.append(payload)
            return httpx.Response(200, json={
                'status': 'success', 'queued': True, 'target': payload.get('target')})

        # GET /api/settings is an OPEN endpoint (no token) returning the snapshot.
        if request.method == 'GET' and path == '/api/settings':
            if self.settings_status != 200:
                return httpx.Response(self.settings_status, json={'message': 'settings boom'})
            self.settings_requests.append(dict(request.url.params))
            return httpx.Response(200, json={
                'revision': self.settings_revision, 'settings': self.settings_body})

        return httpx.Response(404, json={'message': f'no route {path}'})


def _transport(mock: _MockACServer) -> httpx.MockTransport:
    return httpx.MockTransport(mock.handle)


# ---------------------------------------------------------------------------
# send_turn
# ---------------------------------------------------------------------------

def test_send_turn_happy_path_performs_handshake_and_encrypts():
    """A turn reaches /api/message genuinely encrypted: the handler's own
    server-side shared secret decrypts it to {'target', 'text'}, and the
    plaintext response dict is returned."""
    mock = _MockACServer()
    result = send_turn(port=8127, content='build the thing',
                       agent_id='Maine', instance='test', transport=_transport(mock))

    # Returned value is the plaintext /api/message response (nothing to decrypt).
    assert result == {'status': 'success', 'queued': True, 'target': 'Maine'}
    # The handler decrypted exactly one payload with its own derived secret —
    # proving the client handshook (X25519) and AES-GCM-encrypted with that secret.
    assert mock.injected == [{'target': 'Maine', 'text': 'build the thing'}]
    assert len(mock.sessions) == 1


def test_send_turn_custom_agent_id_is_encrypted_into_payload():
    """A non-default agent_id is what actually lands in the encrypted payload."""
    mock = _MockACServer()
    result = send_turn(port=9000, content='ping', agent_id='Atlas',
                       transport=_transport(mock))

    assert result['target'] == 'Atlas'
    assert mock.injected == [{'target': 'Atlas', 'text': 'ping'}]


def test_send_turn_accepts_instance_label_without_changing_request():
    """``instance`` is informational: same port/agent yields the same wire payload
    whether or not it is given."""
    mock = _MockACServer()
    send_turn(port=8127, content='hi', agent_id='Maine', instance='test',
              transport=_transport(mock))
    send_turn(port=8127, content='hi', agent_id='Maine', transport=_transport(mock))
    # Both injected payloads identical and target-bound to the agent_id, not 'test'.
    assert mock.injected == [{'target': 'Maine', 'text': 'hi'}, {'target': 'Maine', 'text': 'hi'}]


def test_send_turn_handshake_non_200_raises_ac_error():
    """A non-200 /api/handshake surfaces as ACError before any message is sent."""
    mock = _MockACServer(handshake_status=503)

    with pytest.raises(ACError) as exc:
        send_turn(port=8127, content='nope', transport=_transport(mock))

    assert '503' in str(exc.value)
    assert mock.injected == []  # never reached /api/message


def test_send_turn_act_client_method_matches_module_function():
    """The functional module-level ``send_turn`` and the ``ACTestClient`` method
    behave identically (the function is a thin facade over the class)."""
    mock = _MockACServer()
    via_class = ACTestClient(port=8127, agent_id='Maine', transport=_transport(mock))
    result = via_class.send_turn('via method')
    assert result == {'status': 'success', 'queued': True, 'target': 'Maine'}
    assert mock.injected == [{'target': 'Maine', 'text': 'via method'}]
    assert _send_turn_func is send_turn


# ---------------------------------------------------------------------------
# get_settings
# ---------------------------------------------------------------------------

def test_get_settings_happy_path_open_endpoint_no_token():
    """GET /api/settings returns the snapshot dict and is sent without a token."""
    mock = _MockACServer()
    result = get_settings(port=8127, transport=_transport(mock))

    assert result == {'revision': 7, 'settings': {'effort_level': 'medium', 'model': 'gpt'}}
    assert mock.settings_requests == [{}]  # open endpoint — no token param


def test_get_settings_non_200_raises_ac_error():
    """A non-200 GET /api/settings surfaces as ACError with the status code."""
    mock = _MockACServer(settings_status=500)

    with pytest.raises(ACError) as exc:
        get_settings(port=8127, transport=_transport(mock))

    assert '500' in str(exc.value)
    assert exc.value.status_code == 500
