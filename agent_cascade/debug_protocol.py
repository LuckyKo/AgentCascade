"""Structured self-debugging protocol injected when an agent's STUCK signal fires.

This module is purely additive: it provides the prompt text and a read-only
evidence gatherer. It performs no LLM calls, spawns no subprocess, and touches
no network — only ``open()`` + string slicing.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# How many lines of context to include on each side of the error line in
# debug_context's surrounding_context.
_CONTEXT_RADIUS = 7

DEBUG_PROTOCOL_PROMPT = """\
You've hit the same error {count} times. Apply the 5-phase debugging protocol:

PHASE 1 — REPRODUCE (1 attempt)
  Re-run the failing operation with the same args. Capture: exact error, traceback, exit code.
  If it doesn't reproduce → the failure was transient; log it and move on.

PHASE 2 — MINIMIZE (2 attempts)
  Identify the smallest input/change that triggers the failure.
  For code: bisect the function. For tool calls: reduce args to the minimal failing subset.

PHASE 3 — TRACE (3 frames max)
  Read the traceback line-by-line. For each frame, read the source at that line.
  Identify the FIRST line where actual state diverges from expected state (root cause, not symptom).

PHASE 4 — HYPOTHESIZE
  Form a one-sentence hypothesis: "The bug is at line N because X, which causes Y."
  The hypothesis must name a SPECIFIC code change (not "add error handling").
  If vague → go back to PHASE 3.

PHASE 5 — FIX + VERIFY (2 cycles max)
  Apply ONE targeted change. Re-run the reproduction from PHASE 1.
  If it passes → done. If it fails → the hypothesis was wrong; go back to PHASE 3.

Total budget: ~8 tool calls. Do NOT flail — each phase has a bounded budget.
"""


def stuck_trigger_message(count: int) -> str:
    """Return the debugging protocol prompt with the repeat count filled in.

    Injected as a system message when the behavioral monitor's STUCK signal fires.
    """
    return DEBUG_PROTOCOL_PROMPT.format(count=count)


def debug_context(file: str, line: int, error: str = '') -> dict:
    """Gather read-only evidence around an error location.

    Not a registered tool — it is a helper the agent can invoke to pull the exact
    source line and a window of surrounding context for a reported error. Opens the
    file read-only; never writes. Missing files are handled gracefully.

    Args:
        file: Path to the source file.
        line: 1-based line number of the error.
        error: Optional error text, echoed back verbatim in the result.

    Returns:
        dict with keys: error, source_at_error, surrounding_context, file_exists, line_count.
    """
    try:
        with open(file, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except (OSError, ValueError) as exc:
        logger.debug('debug_context: could not read %s: %s', file, exc)
        return {
            'error': error,
            'source_at_error': '',
            'surrounding_context': '',
            'file_exists': False,
            'line_count': 0,
        }

    target_idx = line - 1
    in_range = 0 <= target_idx < len(lines)

    return {
        'error': error,
        'source_at_error': lines[target_idx].rstrip('\n') if in_range else '',
        'surrounding_context': ''.join(
            lines[max(0, target_idx - _CONTEXT_RADIUS):
                   min(len(lines), target_idx + _CONTEXT_RADIUS + 1)]
        ),
        'file_exists': True,
        'line_count': len(lines),
    }
