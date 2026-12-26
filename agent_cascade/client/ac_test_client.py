"""Synchronous, test-oriented driver for AgentCascade's REST control plane.

A thin wrapper over the existing :class:`ACClient`
(``agent_cascade.telegram_bridge.ac_client``) — the X25519 + AES-GCM handshake
and payload encryption are reused verbatim and never duplicated here. This module
only bridges AC's async client into a stateless, one-call-at-a-time sync surface
suitable for driving real turns against a running instance (and for unit tests
with an injected ``httpx`` transport).

Two entry points:

* :func:`send_turn` / :class:`ACTestClient` — do the handshake and POST an
  encrypted message to ``/api/message``. The response is **plaintext JSON**
  (``{'status': 'success', 'queued': True, 'target': ...}``), NOT encrypted; there
  is nothing to decrypt on the way back.
* :func:`get_settings` — ``GET /api/settings`` (an open, token-free endpoint)
  returning ``{'revision': int, 'settings': {...}}``. Used to check whether a
  config change is live on a given instance.

Each helper constructs a fresh client per call and closes it inside the same
``asyncio``/``httpx`` lifecycle, so helpers are stateless and safe to call
repeatedly without a persistent event loop.
"""

import asyncio
from typing import Any, Dict, Optional

import httpx

from agent_cascade.settings import TG_HTTP_REQUEST_TIMEOUT_SEC
from agent_cascade.telegram_bridge.ac_client import ACClient, ACError


class ACTestClient:
    """Sync, stateless facade over :class:`ACClient` for a single AC instance.

    The instance is selected by ``port`` (loopback). ``agent_id`` is the target
    agent for injected turns (mirrors ``ACClient.target_agent``).

    Unlike the bridge's long-lived ``ACClient`` (which caches its token across a
    shared event loop), a fresh :class:`ACClient` is built and torn down inside
    each :meth:`send_turn` call so the helper carries no session state and is
    safe to call from sync code with ``asyncio.run``.
    """

    def __init__(self, port: int, agent_id: str = 'Maine',
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.base_url = f'http://127.0.0.1:{port}'
        self.agent_id = agent_id
        self.transport = transport

    def send_turn(self, content: str) -> Dict[str, Any]:
        """Drive one turn: handshake, then POST an encrypted message.

        Returns the plaintext ``/api/message`` response dict — no decryption is
        performed (AC does not encrypt its reply).
        """
        async def _go() -> Dict[str, Any]:
            # Build inside the running loop so ACClient's asyncio.Lock binds to it,
            # and __aenter__/__aexit__ open/close the AsyncClient within the same loop.
            async with ACClient(base_url=self.base_url, target_agent=self.agent_id,
                                transport=self.transport) as client:
                return await client.inject_message(content)

        return asyncio.run(_go())


def send_turn(port: int, content: str, agent_id: str = 'Maine',
              instance: Optional[str] = None,
              transport: Optional[httpx.AsyncBaseTransport] = None) -> Dict[str, Any]:
    """Push a single turn into a running AC instance and return its response.

    Performs the X25519 handshake and sends an AES-GCM-encrypted message to
    ``/api/message``. The response is **plaintext JSON**
    (``{'status': 'success', 'queued': True, 'target': ...}``) — AC does not
    encrypt its reply, so there is nothing to decrypt.

    The target AC instance is selected by ``port`` (loopback). ``instance`` is an
    informational label for the AC instance (e.g. ``'test'`` for the 8127 dev
    instance) accepted purely for call-site clarity; it does not affect the
    request. ``agent_id`` is the agent the turn is injected into.

    Reuses :class:`ACClient` — no crypto is duplicated here. Returns the decoded
    ``/api/message`` response dict.
    """
    del instance  # informational only; the port selects the instance
    return ACTestClient(port, agent_id=agent_id, transport=transport).send_turn(content)


def get_settings(port: int,
                 transport: Optional[httpx.BaseTransport] = None) -> Dict[str, Any]:
    """Read an AC instance's live settings snapshot (``GET /api/settings``).

    ``/api/settings`` is an open, token-free endpoint returning
    ``{'revision': int, 'settings': {...}}``. Useful paired with :func:`send_turn`
    for "is my config live on this instance" checks.

    Raises :class:`ACError` on a non-200 response.
    """
    base_url = f'http://127.0.0.1:{port}'
    with httpx.Client(base_url=base_url, transport=transport,
                      timeout=httpx.Timeout(TG_HTTP_REQUEST_TIMEOUT_SEC)) as client:
        resp = client.get('/api/settings')
        if resp.status_code != 200:
            raise ACError(f'/api/settings failed ({resp.status_code}): {resp.text[:300]}',
                          status_code=resp.status_code)
        return resp.json()
