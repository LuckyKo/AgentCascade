"""Regression tests for exact (Tier-1) loop detector audit fixes.

Covers:
- Newest-start-first ordering: a newer longer-period loop at the tail must win
  over an older shorter-period loop earlier in the window.
- Window selection: EXACT_WINDOW counts non-SYSTEM messages, so a thick tail of
  SYSTEM messages cannot evict real conversation messages from the window.
- Window absolute indices: interleaved SYSTEM messages are skipped without
  reindexing, keeping pop_count aligned with the full message list.
"""

from agent_cascade.exact_loop_detect import EXACT_WINDOW, detect_exact_loop
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, USER, Message


def test_newest_tail_loop_beats_older_shorter_period_loop():
    """A newer L=2 loop at the tail must beat an older L=1 repetition."""
    msgs = [Message(role=ASSISTANT, content='stuck') for _ in range(3)]
    for _ in range(3):
        msgs.append(Message(role=USER, content='q'))
        msgs.append(Message(role=ASSISTANT, content='a'))

    result = detect_exact_loop(msgs)
    assert result is not None
    reason, pop_count = result
    assert 'period=2' in reason, f"expected newest tail loop (L=2), got: {reason}"
    # Second repetition of the tail loop starts at index 5; popping 4 trailing
    # messages keeps exactly one occurrence of the recent loop.
    assert pop_count == len(msgs) - 5


def test_window_counts_non_system_messages_only():
    """SYSTEM messages at the tail are skipped, not counted toward EXACT_WINDOW."""
    msgs = []
    for i in range(10):
        msgs.append(Message(role=USER, content=f'filler_q_{i}'))
        msgs.append(Message(role=ASSISTANT, content=f'filler_a_{i}'))
    for _ in range(3):
        msgs.append(Message(role=USER, content='loop_q'))
        msgs.append(Message(role=ASSISTANT, content='loop_a'))
    # A full window of SYSTEM-only tail: the last EXACT_WINDOW raw messages
    # contain zero non-SYSTEM messages. The non-SYSTEM window still includes
    # the looping messages before them.
    msgs.extend(Message(role=SYSTEM, content=f'sys_{i}') for i in range(EXACT_WINDOW))

    result = detect_exact_loop(msgs)
    assert result is not None, 'loop within the 60 non-SYSTEM window must be detected'
    reason, pop_count = result
    assert 'period=2' in reason, reason
    assert pop_count > 0


def test_window_preserves_absolute_indices_with_interleaved_system():
    """pop_count uses full-list indices even when SYSTEM messages are interleaved."""
    pat = [Message(role=USER, content='q'), Message(role=ASSISTANT, content='a')]
    msgs = []
    for i in range(3):
        msgs.append(Message(role=SYSTEM, content=f'sys_{i}'))
        msgs.extend(pat)

    result = detect_exact_loop(msgs)
    assert result is not None
    _, pop_count = result
    # The three repetitions occupy non-SYSTEM indices 0..5 at absolute indices
    # 1,2 (rep 1), 4,5 (rep 2), 7,8 (rep 3). Keeping exactly the first
    # occurrence means popping from absolute index 4 onward → 9 - 4 = 5.
    assert pop_count == len(msgs) - 4
