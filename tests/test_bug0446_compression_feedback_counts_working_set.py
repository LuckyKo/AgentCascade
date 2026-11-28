"""Post-compression feedback must count the LLM working set, not the raw log.

The compression *trigger* was switched to the LLM working set (slice_history_for_llm)
by BUG_0443, but the user-facing post-compression *feedback* still summed its numerator
over the raw persisted superset (``instance.conversation``) while dividing by the
working-set window. After any compression whose raw log is larger than the culled
working set, the readout can exceed 100% — the reported symptom was
``124802/122000 tokens (102.3% used)``.

Numerator and denominator must share ONE basis. The feedback wrapper
``_authoritative_usage`` now culls the conversation to the LLM working set before
measuring, so the four in-scope feedback sites report the same working-set view the
trigger uses.

This drives the real ``slice_history_for_llm`` on a SCATTERED-marker conversation (one
compression marker sitting in the middle of the raw log, with large non-marker history
BEFORE it). That layout forces the slice's *cull branch* (which drops the non-marker,
non-U0 history before the last marker), so the raw superset strictly exceeds the window
while the culled working set comfortably fits inside it.
"""

from __future__ import annotations

import re
import threading
from unittest.mock import patch

from agent_cascade.compression.handler import CompressionHandler, _authoritative_usage
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.pool.conversation import ConversationMixin
from agent_cascade.prompts.dna import COMPRESSION_MARKER

NAME = 'bug0446-agent'
# Deterministic per-message token stub: every message counts as this many tokens so the
# window math is exact and independent of the real tokenizer.
TOKENS_PER_MSG = 1000
TOOLS = 2000            # estimate_functions_tokens stub
MAX_TOKENS = 97_000
RESERVE = 0
EFFECTIVE_LIMIT = MAX_TOKENS - RESERVE

N_RAW_HISTORY = 200     # non-marker history BEFORE the marker (dropped by the cull)
N_TAIL = 10             # active messages AFTER the marker (kept in the working set)
MARKER_TEXT = COMPRESSION_MARKER + ' earlier context summarized here.'

FEEDBACK_RE = re.compile(r'Context: (\d+)/(\d+) tokens \(([\d.]+)% used\)')


def _make_msg(role, content):
    return Message(role=role, content=content)


def _msg_field(msg, field, default=''):
    """Same semantics as AgentPool._msg_field (dict-or-Message attribute access)."""
    return msg.get(field, default) if isinstance(msg, dict) else getattr(msg, field, default)


class _Settings:
    def __init__(self, reserve):
        self.compression_context_reserve_tokens = reserve


class _Instance:
    def __init__(self, conv):
        self.instance_name = NAME
        self.agent_class = 'coder'
        self.conversation = conv
        self._compression_lock = threading.RLock()
        self._allocated_max_input_tokens = 1234


class _Pool(ConversationMixin):
    """Minimal pool exercising the REAL ``slice_history_for_llm`` (the unit under test).

    ConversationMixin supplies slice_history_for_llm, _dedupe_marker_messages and
    _maybe_insert_spine_toc; only ``_msg_field`` and the instance/settings/get_template
    surface that measure_context_usage reads have to be provided.
    """
    _msg_field = staticmethod(_msg_field)

    def __init__(self, instance):
        self.instances = {NAME: instance}
        self.settings = _Settings(RESERVE)

    def get_template(self, agent_class):
        return object()

    def get_instance(self, name):
        return self.instances.get(name)

    def get_conversation(self, instance_name):
        inst = self.instances.get(instance_name)
        if inst is None:
            return []
        with inst._compression_lock:
            return list(inst.conversation)


def _scattered_conversation() -> list[Message]:
    """Raw superset: SYSTEM, U0, a large NON-MARKER history block, ONE compression
    marker sitting mid-log, then an active tail.

    slice_history_for_llm keeps [SYS][U0][marker][tail] and DROPS the whole raw block
    between U0 and the marker — exactly the superset-only content whose inclusion let the
    old numerator exceed the working-set window.
    """
    conv = [_make_msg(SYSTEM, 'You are a coding agent.'), _make_msg(USER, 'Initial task.')]
    conv.extend(_make_msg(USER, f'raw history message {i}') for i in range(N_RAW_HISTORY))
    conv.append(_make_msg(USER, MARKER_TEXT))
    conv.extend(_make_msg(USER, f'active tail message {i}') for i in range(N_TAIL))
    return conv


def _fake_stats(msg):
    return {'tokens': TOKENS_PER_MSG}


def _run_authoritative(conv):
    """Call the feedback wrapper directly on the raw superset and return
    (feedback_text, tokens_after, max_tokens)."""
    instance = _Instance(conv)
    pool = _Pool(instance)
    with patch('agent_cascade.compression.core.get_message_stats', side_effect=_fake_stats), \
         patch('agent_cascade.compression.core._get_active_functions_from_template',
               return_value=[{'name': 'f'}]), \
         patch('agent_cascade.compression.core.estimate_functions_tokens', return_value=TOOLS), \
         patch('agent_cascade.api_integration_pkg.tokens._resolve_max_tokens', return_value=MAX_TOKENS):
        tokens_after, max_tokens = _authoritative_usage(pool, instance, conv, 0, 0)
    text = CompressionHandler._format_compression_feedback('forced', N_RAW_HISTORY, tokens_after, max_tokens)
    return text, tokens_after, max_tokens


class TestFeedbackCountsWorkingSet:
    def test_feedback_numerator_is_working_set_not_raw_superset(self):
        conv = _scattered_conversation()
        raw_history = [m for m in conv if m.content.startswith('raw history message')]
        marker_msg = next(m for m in conv if m.content == MARKER_TEXT)
        working_set = _Pool(_Instance(conv)).slice_history_for_llm(conv)

        # The fixture must genuinely exercise the cull branch: the raw history block is
        # dropped and the marker + tail survive.
        assert len(working_set) < len(conv), 'fixture did not trigger the slice cull branch'
        for m in raw_history:
            assert m not in working_set, 'pre-marker raw history must be culled from the working set'
        assert marker_msg in working_set, 'the compression marker must stay in the working set'

        raw_numerator = sum(_fake_stats(m)['tokens'] for m in conv) + TOOLS

        text, tokens_after, max_tokens = _run_authoritative(conv)

        # Denominator is the working-set window.
        assert max_tokens == EFFECTIVE_LIMIT, f'denominator must be the window, got {max_tokens}'
        # Numerator is the culled working set (+ tool schema), NOT the raw superset.
        expected = len(working_set) * TOKENS_PER_MSG + TOOLS
        assert tokens_after == expected, (
            f'numerator must be the working-set count {expected}, got {tokens_after} '
            f'(raw-superset count is {raw_numerator})')
        # The symptom is impossible once the basis agrees: the working set fits the window.
        assert tokens_after <= EFFECTIVE_LIMIT, (
            f'working set ({tokens_after}) must fit the window ({EFFECTIVE_LIMIT})')

        m = FEEDBACK_RE.search(text)
        assert m, f'no context clause in feedback: {text!r}'
        assert int(m.group(1)) == expected
        assert float(m.group(3)) <= 100.0, f'pct must not exceed 100: {m.group(3)}'

    def test_symptom_case_raw_superset_would_exceed_window(self):
        """Sanity: this conversation IS the symptom shape — counting the raw superset
        would yield pct > 100, which is exactly what the old code did."""
        conv = _scattered_conversation()
        raw_numerator = sum(_fake_stats(m)['tokens'] for m in conv) + TOOLS
        assert raw_numerator > EFFECTIVE_LIMIT, (
            'fixture must put the raw superset over the window to reproduce the symptom')

        _text, tokens_after, max_tokens = _run_authoritative(conv)
        # Post-fix the reported figure sits well inside the window (working-set basis).
        assert tokens_after < max_tokens, (
            f'fixed numerator ({tokens_after}) must sit below the window ({max_tokens})')
