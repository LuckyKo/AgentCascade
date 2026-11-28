"""BUG_0444 — UI state must ship the CULLED LLM working set, not the raw log.

Background
----------
BUG_0442 made ``instance.conversation`` hold the full RAW log (markers at their
scattered positions) so the logger's resume-reconcile stops re-emitting duplicate
tail markers — that is correct and stays. But the UI state builder then serialized
that ENTIRE raw log to the browser: on a big session that ships ~12K messages
(~28MB) and session load becomes unusably slow. Pre-0442 the conversation WAS the
culled working set, so the UI payload was tiny.

The fix lives entirely in ``state_builder``: both UI-state chokepoints
(``get_agent_state_from_pool`` and ``_serialize_instance``) now serialize
``pool.slice_history_for_llm(conversation)`` — the same culled working set the LLM
receives — and report the count of THAT list. The raw pre-marker log is intentionally
not shipped; it stays in memory for persistence and is recoverable from the L2 spine
archive. For a marker-free (fresh) conversation the slice returns the full list, so
the fresh-session UI is byte-identical.

These tests model the contract at the chokepoint boundary (the functions' job is
"slice then ship"), using a fake pool whose ``slice_history_for_llm`` simulates
culling. Harness mirrors the MagicMock ``_mk_inst``/``_mk_pool`` helpers in
``test_state_builder.py``.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

from agent_cascade.api_integration_pkg import state_builder


def _mk_ui_inst(conversation, name='agent-1'):
    inst = MagicMock()
    inst.instance_name = name
    inst.agent_class = 'assistant'
    inst._state_lock = threading.RLock()
    inst._compression_lock = threading.RLock()
    inst.conversation = conversation
    inst._last_endpoint_config = None
    inst._streaming_responses = []
    return inst


def _mk_ui_pool(inst, keep):
    """Fake pool. ``keep`` = number of trailing messages ``slice_history_for_llm``
    returns from a given history (simulates the culled working set)."""
    from unittest.mock import MagicMock
    pool = MagicMock()
    pool.get_instance = lambda name: inst if name == inst.instance_name else None
    pool.is_instance_halted = lambda name: False
    pool.has_messages = lambda name: False
    pool.get_queue_messages = lambda name: []
    pool.is_paused = lambda: False
    # Cull to the trailing `keep` messages; if keep >= len, returns the full list
    # (marker-free / fresh path).
    pool.slice_history_for_llm.side_effect = lambda history: list(history[-keep:] if keep else history)
    return pool


def _raw_log(n, prefix='raw'):
    # Distinct ts per message so _msg_fingerprint is collision-free.
    return [{'role': 'user', 'content': f"{prefix}-{i}", 'ts': i} for i in range(n)]


class TestShipCulledWorkingSet:
    def test_get_agent_state_from_pool_ships_culled_not_raw(self):
        """Large raw log + small culled set → messages + message_count reflect the CULLED set."""
        raw = _raw_log(1000)
        culled_n = 10
        inst = _mk_ui_inst(raw)
        pool = _mk_ui_pool(inst, keep=culled_n)

        out = state_builder.get_agent_state_from_pool(pool, 'agent-1')

        assert len(out['messages']) == culled_n, (
            'BUG_0444 regression: get_agent_state_from_pool shipped %d messages '
            '(raw=%d); expected the culled working set (%d)'
            % (len(out['messages']), len(raw), culled_n)
        )
        # message_count must match what is actually shipped, not len(conversation).
        assert out['message_count'] == culled_n
        assert out['message_count'] < len(raw)

    def test_serialize_instance_ships_culled_not_raw(self, monkeypatch):
        """Large raw log + small culled set → messages + history_count reflect the CULLED set."""
        # MagicMock pool makes the real _get_max_tokens_for_instance choke on arithmetic;
        # patch it to an int so only the message-ship path is under test.
        monkeypatch.setattr(state_builder, '_get_max_tokens_for_instance', lambda pool, inst: 8192)

        raw = _raw_log(1000)
        culled_n = 10
        inst = _mk_ui_inst(raw, name='ser-1')
        pool = _mk_ui_pool(inst, keep=culled_n)

        out = state_builder._serialize_instance(inst, pool, include_messages=True)

        assert len(out['messages']) == culled_n, (
            'BUG_0444 regression: _serialize_instance shipped %d messages (raw=%d); '
            'expected the culled working set (%d)'
            % (len(out['messages']), len(raw), culled_n)
        )
        assert out['history_count'] == culled_n

    def test_marker_free_fresh_session_unchanged(self, monkeypatch):
        """Marker-free (slice returns full list) → full conversation shipped, count == full length."""
        monkeypatch.setattr(state_builder, '_get_max_tokens_for_instance', lambda pool, inst: 8192)

        conv = _raw_log(20, prefix='fresh')
        inst = _mk_ui_inst(conv, name='fresh-1')
        pool = _mk_ui_pool(inst, keep=len(conv))  # slice returns everything

        out = state_builder.get_agent_state_from_pool(pool, 'fresh-1')
        assert len(out['messages']) == 20
        assert out['message_count'] == 20

        inst2 = _mk_ui_inst(conv, name='fresh-2')
        pool2 = _mk_ui_pool(inst2, keep=len(conv))
        out2 = state_builder._serialize_instance(inst2, pool2, include_messages=True)
        assert len(out2['messages']) == 20
        assert out2['history_count'] == 20
