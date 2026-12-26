"""Shared, test-oriented driver for AgentCascade's REST control plane.

This package wraps the already-existing E2E-encrypted :class:`ACClient`
(``agent_cascade.telegram_bridge.ac_client``) with a synchronous, per-call facade
so a test (or script) can push a single turn into a running AC instance and probe
its settings without hand-rolling the X25519 / AES-GCM exchange. It reuses the
bridge client verbatim — no crypto is duplicated here.
"""

from agent_cascade.client.ac_test_client import (
    ACTestClient,
    get_settings,
    send_turn,
)

__all__ = ['ACTestClient', 'get_settings', 'send_turn']
