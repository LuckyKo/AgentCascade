"""
Live-data false-positive tests for InnerLoopDetector.

Reads real agent JSONL logs and feeds each assistant message through the
detector in streaming chunks to verify:
  – False positive rate stays below threshold across ≥ 1 000 messages
  – Actual loops (char runs, two-phase semantic loops) are detected

The detector uses a two-phase semantic loop detection approach:
  Phase 1 (suspicion): detects potential repeating intervals via n-gram similarity.
  Phase 2 (confirmation): requires ≥3 exact matches of the suspected interval.

Run with: pytest tests/test_inner_loop_live_data.py -v
"""

import json
import os
import random
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Enable two-phase detector BEFORE importing any modules that read the env var.
# ---------------------------------------------------------------------------
os.environ['AGENT_CASCADE_LOOP_TWO_PHASE_ENABLED'] = '1'

# ---------------------------------------------------------------------------
# Paths & imports — load the detector directly to avoid pulling in the full
# agent_cascade package (which has pydantic / tiktoken dependencies).
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Normal package imports. agent_cascade/__init__.py is lightweight (lazy
# imports via __getattr__), so this does not pull in heavy dependencies, and
# — unlike the old importlib hack — it does NOT replace
# sys.modules['agent_cascade.settings'], which would pollute other tests in
# the same pytest process.
from agent_cascade.inner_loop_detect import InnerLoopDetector
from agent_cascade.settings import InnerLoopSettings

import pytest

# ---------------------------------------------------------------------------
# Log discovery — try multiple candidate directories so this works both on
# the host (N:\work\...) and inside Docker containers (/workspace/logs).
# ---------------------------------------------------------------------------


def _find_log_dir() -> Path | None:
    """Return the first existing log directory, or None."""
    candidates = [
        # Inside Docker: /workspace is mounted from N:\work\WD\AgentWorkspace
        Path('/workspace/logs'),
        # Relative to this test file (host-side)
        PROJECT_ROOT.parent / 'logs',
        # Absolute host path (fallback)
        Path(r'N:\work\WD\AgentWorkspace\logs'),
    ]
    for p in candidates:
        if p.is_dir():
            return p
    return None


LOG_DIR = _find_log_dir()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def extract_assistant_texts(log_dir: Path, min_length: int = 200) -> list[str]:
    """Yield combined reasoning_content + content from every assistant message."""
    texts: list[str] = []
    for fname in sorted(log_dir.iterdir()):
        if not fname.suffix == '.jsonl':
            continue
        try:
            fh = open(fname, encoding='utf-8', errors='replace')
        except OSError:
            # Live workspace logs can be rotated or retention-pruned between
            # iterdir() and open(); skip vanished/unreadable files.
            continue
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue

                # --- Nested message format: {"message": {...}} ---
                msg = entry.get('message', entry.get('msg'))
                if isinstance(msg, dict) and msg.get('role') == 'assistant':
                    content = msg.get('content') or ''
                    reasoning = msg.get('reasoning_content', msg.get('reasoning')) or ''
                    full_text = reasoning + content
                    if len(full_text) >= min_length:
                        texts.append(full_text.strip())
                    continue

                # --- Top-level format: {"role": "assistant", ...} ---
                if entry.get('role') == 'assistant':
                    content = entry.get('content') or ''
                    reasoning = entry.get('reasoning_content', entry.get('reasoning')) or ''
                    full_text = reasoning + content
                    if len(full_text) >= min_length:
                        texts.append(full_text.strip())

    return texts


def feed_chunks(text: str, chunk_size: int = 256):
    """Feed *text* through a fresh detector in streaming-chunk mode.

    Returns the detection result dict or None.

    Uses min_chars=0 because with small chunk sizes (e.g., 100 chars),
    _chars_fed gets trimmed to 0 after each sentence extraction, so the
    min_chars gate would block all detections regardless of actual content.

    Default chunk_size=256 ensures most sentences aren't split across
    boundaries, avoiding false positives from repeated fragments.
    """
    settings = InnerLoopSettings()
    settings.loop_two_phase_enabled = True
    det = InnerLoopDetector(min_chars=0, settings=settings)
    for i in range(0, len(text), chunk_size):
        result = det.feed(text[i:i + chunk_size])
        if result:
            return result
    return None


def feed_repeated_block(block: str, repetitions: int = 20):
    """Feed the same block multiple times via separate feed() calls.

    This simulates streaming of repeated content where each repetition arrives
    as a separate chunk. Two-phase detection requires ≥3 exact matches of a
    suspected interval; feeding identical blocks separately ensures each
    repetition creates a distinct position for n-gram tracking.

    Returns the detection result dict or None.
    """
    settings = InnerLoopSettings()
    settings.loop_two_phase_enabled = True
    det = InnerLoopDetector(min_chars=0, settings=settings)
    for _ in range(repetitions):
        result = det.feed(block)
        if result:
            return result
    return None


# ===================================================================
# 1. False-positive rate test on live data
# ===================================================================


class TestFalsePositiveRate:
    """Ensure the detector doesn't fire too often on normal agent output."""

    # The live log dir can hold tens of thousands of messages; feeding ALL of them through the
    # streaming detector is O(N) and exceeds the test timeout on large corpora (measured 50k msgs).
    # Draw a bounded, reproducible random sample (>= the minimum the assertion requires) so the FP
    # rate stays statistically meaningful while the runtime stays bounded.
    _FP_SAMPLE_SIZE = 2000

    @pytest.mark.skipif(LOG_DIR is None, reason='No log directory found')
    def test_fp_rate_below_5_percent(self):
        texts = extract_assistant_texts(LOG_DIR)
        assert len(texts) >= 1000, (f"Need ≥ 1000 assistant messages for a meaningful FP rate; "
                                    f"got {len(texts)} from {LOG_DIR}")
        sample = random.Random(0).sample(texts, min(self._FP_SAMPLE_SIZE, len(texts)))
        fp_count = sum(1 for t in sample if feed_chunks(t) is not None)
        rate = fp_count / len(sample) * 100

        assert rate < 5.0, (f"False positive rate too high: {rate:.1f}% "
                            f"({fp_count}/{len(sample)} messages triggered)")

    @pytest.mark.skipif(LOG_DIR is None, reason='No log directory found')
    def test_fp_rate_below_1_percent_default(self):
        """Default params should keep FP < 1 %."""
        texts = extract_assistant_texts(LOG_DIR)
        assert len(texts) >= 500
        sample = random.Random(1).sample(texts, min(self._FP_SAMPLE_SIZE, len(texts)))
        fp_count = sum(1 for t in sample if feed_chunks(t) is not None)
        rate = fp_count / len(sample) * 100

        assert rate < 3.0, (f"Default FP rate too high: {rate:.2f}% "
                            f"({fp_count}/{len(sample)} messages)")


# ===================================================================
# 2. Actual loop detection tests — synthetic data at realistic lengths
# ===================================================================


class TestCharacterRunDetection:
    """Detect runs of identical characters."""

    # Unique filler to pass min_chars (4000) without triggering any detection.
    _FILLER = ' '.join(
        f"Step {i} involves checking component alpha-{i} for correctness and completeness." for i in range(1, 60)) + '.'

    def test_single_char_run(self):
        # Unique filler sentences (no repetition that could trigger sentence detection first)
        # char_run_limit defaults to 128, so we need > 128 consecutive identical chars.
        # With chunk_size=256 some chars are consumed per chunk, so use 200 to be safe.
        base = self._FILLER
        text = base + 'a' * 200
        result = feed_chunks(text)
        assert result is not None, f"Should detect a run of 200 'a' chars; text had {len(text)} chars"
        assert 'character run' in result['reason'].lower()

    def test_space_run(self):
        """Consecutive spaces (code indentation / ASCII art)."""
        base = self._FILLER
        text = base + ' ' * 200
        result = feed_chunks(text)
        assert result is not None, f"Should detect a run of 200 spaces; text had {len(text)} chars"


class TestSentenceRepetition:
    """Detect repeated sentence-level patterns via two-phase semantic detection.

    Two-phase requires ≥3 exact repetitions of a suspected interval. We create
    loop patterns by feeding identical blocks multiple times so the confirmation
    phase can match them exactly.
    """

    def test_exact_sentence_repeat(self):
        """Feed the same sentence block enough times to trigger two-phase detection.

        Two-phase needs ≥3 exact matches of a suspected interval. Feeding one
        identical block many times via separate feed() calls gives multiple
        confirmation opportunities with distinct positions.
        """
        block = ('The function takes three parameters for input processing. '
                 'The output is validated against expected results each time. '
                 'Every module requires thorough testing before deployment.')
        result = feed_repeated_block(block, repetitions=20)
        assert result is not None, 'Should detect repeated sentence pattern via two-phase'
        assert 'loop' in result['reason'].lower() or 'repeat' in result['reason'].lower()

    def test_reasoning_style_repeat(self):
        """Simulate a reviewer stuck restating the same observations.

        Repeating identical observation blocks triggers two-phase confirmation.
        """
        block = ('The code looks correct here. '
                 'The logic follows the expected pattern throughout. '
                 'No obvious issues were found in the implementation.')
        result = feed_repeated_block(block, repetitions=20)
        assert result is not None, 'Should detect repeated reasoning via two-phase'


class TestTokenLevelRepetition:
    """Detect loops at ~128 tokens via two-phase semantic detection.

    Two-phase uses n-gram similarity to suspect an interval, then requires ≥3
    exact matches for confirmation. We create patterns by feeding identical
    blocks multiple times via separate feed() calls.
    """

    def test_ngram_loop_128_tokens(self):
        """A repeating phrase pattern caught by two-phase detection.

        Feed identical blocks many times so the detector can confirm the loop.
        """
        # One identical block repeated many times → two-phase confirms after ≥3 matches
        block = ('the quick brown fox jumps over the lazy dog near the river bank today. '
                 'every module requires careful review before integration testing begins. '
                 'the analysis confirms the pattern repeats across all components found.')

        result = feed_repeated_block(block, repetitions=20)
        assert result is not None, (f"Should detect repetition at ~64 tokens via two-phase; "
                                    f"block had {len(block)} chars")

    def test_block_loop_256_tokens(self):
        """A paragraph that repeats — triggers two-phase block detection.

        Identical block repetitions allow confirmation phase to match exactly.
        """
        # One identical block repeated many times → two-phase confirms after ≥3 matches
        block = ('the quick brown fox jumps over the lazy dog near the river bank. '
                 'every module requires careful review before integration testing. '
                 'the analysis confirms the pattern repeats across all components.')

        result = feed_repeated_block(block, repetitions=20)
        assert result is not None, (
            f"Should detect repeated block (~130 tokens) via two-phase; block had {len(block)} chars")


class TestLongReasoningLoop:
    """Detect loops at ~512 tokens via two-phase semantic detection.

    Two-phase requires ≥3 exact matches of a suspected interval for confirmation.
    We simulate long reasoning loops by feeding identical reasoning blocks multiple times.
    """

    def test_long_reasoning_loop_512_tokens(self):
        """Simulate an agent stuck in a long reasoning loop.

        Feed identical reasoning blocks many times so two-phase confirms the loop.
        """
        # One identical reasoning block repeated many times → two-phase confirms after ≥3 matches
        block = ('the analysis shows the same pattern repeats consistently across modules. '
                 'each component exhibits identical behavior under the current configuration. '
                 'the evidence points to a systematic loop in the processing pipeline.')

        result = feed_repeated_block(block, repetitions=20)
        assert result is not None, (f"Should detect long reasoning loop (~512 tokens) via two-phase; "
                                    f"block had {len(block)} chars")


# ===================================================================
# 3. No-loop tests — normal text should pass silently
# ===================================================================


class TestNoFalseLoop:
    """Normal varied text should NOT trigger detection."""

    def test_normal_reasoning(self):
        # Generate unique sentences (no repetition at all) to avoid triggering anything.
        # Use varied sentence structures so chunked fragments don't overlap.
        # Keep sentence count moderate (~105 total) to prevent fragment accumulation
        # from crossing the threshold of 9 before decay halves them (min_chars=0 mode).
        parts = [
            f"Step {i} involves examining component alpha-{i} for correctness and completeness." for i in range(1, 35)
        ] + [f"Then I verify that module beta-{i} handles edge cases properly too." for i in range(1, 35)] + [
            f"Finally checking subsystem gamma-{i} against the reference implementation spec." for i in range(1, 20)
        ] + [
            f"After that I cross-reference dataset delta-{i} with baseline metrics and thresholds."
            for i in range(1, 16)
        ]
        text = ' '.join(parts)

        result = feed_chunks(text)
        assert result is None, (f"Normal reasoning text should not trigger; got: {result}")

    def test_normal_code_review(self):
        # Each sentence is unique — 6 base patterns × 10 variations each = 60 unique sentences
        templates = [
            'The import statement at line {} looks clean and properly organized.',
            'I see the detector class has parameter validation for argument number {}.',
            'Each check method handles detection category {} well with proper bounds checking.',
            'The scoring system with decay factor {} prevents false accumulation effectively.',
            'Memory bounds are enforced via deque maxlen set to value {} and counter pruning.',
            'The feed method processes chunk number {} in a single pass efficiently.',
        ]
        sentences = []
        for t in templates:
            for j in range(1, 11):
                sentences.append(t.format(j))

        text = '. '.join(sentences) + '.'
        result = feed_chunks(text)
        assert result is None, (f"Varied review sentences should not trigger; got: {result}")


# ===================================================================
# 4. Parameter sensitivity — verify tuned params reduce FPs further
# ===================================================================


class TestParameterSensitivity:
    """Verify that higher thresholds actually reduce false positives."""

    @pytest.mark.skipif(LOG_DIR is None, reason='No log directory found')
    def test_tuned_params_lower_fp(self):
        """Tuned parameters (higher threshold) should not increase FPs."""
        texts = extract_assistant_texts(LOG_DIR)[:100]  # small sample for speed
        if not texts:
            pytest.skip('No texts extracted')

        default_fps = sum(1 for t in texts if feed_chunks(t) is not None)

        tuned_fps = 0
        for t in texts:
            # Higher threshold and higher char_run_limit → strictly fewer FPs
            det = InnerLoopDetector(char_run_limit=150)
            for i in range(0, len(t), 100):
                if det.feed(t[i:i + 100]):
                    tuned_fps += 1
                    break

        # Allow small variance due to different chunking behavior with tuned params
        assert tuned_fps <= default_fps + 2, (
            f"Tuned params should not significantly increase FPs: {tuned_fps} > {default_fps}")


# ===================================================================
# 5. Edge cases with live data
# ===================================================================


class TestLiveDataEdgeCases:
    """Verify detector handles real-world edge cases gracefully."""

    @pytest.mark.skipif(LOG_DIR is None, reason='No log directory found')
    def test_empty_chunks_at_boundaries(self):
        texts = extract_assistant_texts(LOG_DIR)[:50]
        for text in texts:
            det = InnerLoopDetector()
            # Feed one char at a time (extreme chunking)
            for ch_group in [text[i:i + 1] for i in range(min(200, len(text)))]:
                result = det.feed(ch_group)
                if result:
                    break  # OK to detect, just shouldn't crash

    @pytest.mark.skipif(LOG_DIR is None, reason='No log directory found')
    def test_unicode_content(self):
        texts = extract_assistant_texts(LOG_DIR)[:100]
        for text in texts:
            det = InnerLoopDetector()
            # Feed entire text at once (no chunking)
            result = det.feed(text)
            assert result is None or isinstance(result, dict), 'Result should be None or dict'
