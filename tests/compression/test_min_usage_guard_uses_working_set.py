"""Discriminating test: the min-usage guard must measure the WORKING SET, not the raw log.

The agent-triggered min-usage guard in compress_context() refuses compression when
context usage is below ``compression_min_usage_pct``. After the conversation was made the
full persisted raw superset (scattered markers, pre-marker history that never reaches the
LLM), measuring usage on the raw log inflates the ratio and lets the guard under-refuse
wasteful agent-triggered compressions on long sessions.

This test pins the BASIS at the real call site (compress_context, not the helper in
isolation). It builds a raw log far larger than its working set, chooses a window so that
the *working-set* usage is below the threshold while the *raw-superset* usage is above it,
and asserts the guard REFUSES. Against raw-basis code the guard sees inflated usage, does
not refuse, and this test fails (the mutation check).
"""
from typing import List
from unittest.mock import patch

from agent_cascade.compression.core import compress_context
from agent_cascade.llm.schema import SYSTEM, USER, Message
from agent_cascade.prompts.dna import COMPRESSION_MARKER
from agent_cascade.utils.utils import get_message_stats
from tests.conftest import MockAgentPool

_RESERVE_TOKENS = 3000
_MIN_USAGE_PCT = 50.0


class _SettingsStub:
    def __init__(self, reserve_tokens: int = _RESERVE_TOKENS, min_usage_pct: float = _MIN_USAGE_PCT):
        self.compression_context_reserve_tokens = reserve_tokens
        self.compression_min_usage_pct = min_usage_pct


def _msg(role: str, content: str) -> Message:
    return Message(role=role, content=content)


def _marker(content: str = 'Summarized prior turns.') -> Message:
    return _msg(USER, f"{COMPRESSION_MARKER} {content}")


def _build_raw_superset(filler_pairs: int = 40) -> List[Message]:
    """A raw log far larger than its working set.

    Shape (raw superset): [SYS][U0][~filler_pairs big pairs][MARKER][2 small tail pairs]

    slice_history_for_llm culls the big pre-marker region, so the working set
    ([SYS][U0][MARKER][tail]) carries only a small fraction of the raw tokens.
    """
    history: List[Message] = [_msg(SYSTEM, 'You are a test agent'),
                              _msg(USER, 'Initial task question.')]
    for i in range(filler_pairs):
        body = f"Bulk user turn number {i} with a long body of filler text to add tokens " * 3
        history.append(_msg(USER, body))
        history.append(_msg('assistant', f"Bulk assistant reply number {i} with filler text " * 3))
    history.append(_marker())
    # A few small tail pairs keep the active region above the "active set too small"
    # guard (needs >=3) without adding many tokens to the working set, so under the buggy
    # raw basis the only thing that could refuse is the min-usage guard itself.
    for j in range(2):
        history.append(_msg(USER, f"tail question {j}"))
        history.append(_msg('assistant', f"tail reply {j}"))
    return history


def _message_tokens(messages) -> int:
    """Guard's message-only numerator: the same sum measure_context_usage computes
    when the pool exposes no template (tool-schema path is skipped on MockAgentPool)."""
    return sum(get_message_stats(m)['tokens'] for m in messages)


class TestMinUsageGuardMeasuresWorkingSet:
    def test_raw_log_far_bigger_than_working_set_below_threshold_refuses(self):
        """Working-set usage < threshold while raw-superset usage > threshold → REFUSE.

        Discriminating: on the culled (correct) basis the guard refuses; on the raw
        (buggy) basis the inflated ratio sits above the threshold and the guard proceeds,
        so the refusal assertion fails.
        """
        raw = _build_raw_superset()
        pool = MockAgentPool(raw)
        pool.settings = _SettingsStub()

        work_tokens = _message_tokens(pool.slice_history_for_llm(raw))
        raw_tokens = _message_tokens(raw)
        # The fixture must actually be discriminating: the two bases must straddle the
        # threshold. Choose max_tokens so 50% of the effective window (work+raw) falls
        # strictly between work_tokens and raw_tokens.
        assert work_tokens < raw_tokens, 'fixture must make the working set far smaller than raw'
        effective_limit = work_tokens + raw_tokens  # 50% line = (work+raw)/2, strictly between
        max_tokens = effective_limit + _RESERVE_TOKENS

        work_pct = work_tokens / effective_limit * 100
        raw_pct = raw_tokens / effective_limit * 100
        assert work_pct < _MIN_USAGE_PCT < raw_pct, \
            f"threshold must separate the bases: work={work_pct:.1f}%, raw={raw_pct:.1f}%"

        with patch('agent_cascade.api_integration_pkg.tokens._resolve_max_tokens', return_value=max_tokens), \
             patch('agent_cascade.compression.core.invoke_compression_agent') as mock_invoke:
            mock_invoke.return_value = ('Fresh compression summary', '')
            result = compress_context(agent_pool=pool, target_agent_name='TestAgent',
                                      fraction=0.5, mode='auto')

        # Correct (working-set) basis → refused. No LLM call, no pool mutation.
        assert result.success is False
        assert 'min-usage guard' in (result.error or '')
        mock_invoke.assert_not_called()
        assert pool.get_conversation('TestAgent') == raw
