"""Tool-call loop detection — Tier 2 (fuzzy) checker for tool-call failure loops.

Complements :func:`agent_cascade.exact_loop_detect.detect_exact_loop` (Tier 1,
exact contiguous pattern matcher) with a trailing-run scan over
(function_call, function_output) pairs:

* **Layer 1** — ≥5 trailing same-action pairs with byte-identical or
  terminal-error outputs (async-shell polling loops).
* **Layer 2** — ≥6 trailing same-tool failing pairs with near-duplicate cores
  and an identical failure class. Covers ALL tools: shell_cmd compares its
  pipe-stripped core command plus an identical-target-set gate; every other tool
  compares its canonical args JSON (volatile keys dropped) with no target gate
  (e.g. repeated near-identical failing code_interpreter probes).

FUNCTION output normalization: raw tool replies carry per-call system-injected
noise (verdict banners, elapsed markers, justification prose, truncation
notices, timestamps); :func:`_normalize_output` strips it at pair-extraction
time, so FUNCTION content is a WEAK signal — detection identity comes from the
LLM-generated function_calls; the output only gates stability / failure class.

See reports/loop_detector_research.md (algorithm design) and
reports/tool_loop_detect_IMPL.md (implementation notes).

The module is self-contained: it does not modify or import from
``loop_detection.py`` (aside from the shared message schema constants).
"""

from __future__ import annotations

import json
import re
from collections import deque
from difflib import SequenceMatcher
from typing import List, Optional, Tuple, Union

from agent_cascade.llm.schema import ASSISTANT, FUNCTION, ROLE, Message
from agent_cascade.operation_manager.approval_provenance import APPROVER_REASON_LABEL
from agent_cascade.settings import TOOL_LOOP_SIM_THRESHOLD

# ── Tunables (validated against real failure samples) ───────────────────────
# NOTE: the regex constants below serve a different algorithm than the patterns
# in loop_detection.py (exact contiguous matching vs. normalization/trailing-run
# scanning). The two modules evolve independently — patterns are intentionally
# NOT shared between them.

#: Arg keys that vary per call but carry no semantic weight for loop purposes.
VOLATILE_ARG_KEYS = frozenset({'justification'})

#: shell_cmd control directives reduced to (directive, tool_id).
SHELL_DIRECTIVES = frozenset({'__status', '__wait', '__kill', '__ctrl_c'})

#: Output patterns that indicate a terminal (no-retry) error condition.
#: INTENTIONALLY MINIMAL — each pattern must be high-precision (a hit means the
#: retry will never succeed). Extend from field telemetry only: when a new
#: terminal-error phrasing shows up in loop incidents, add it here with a test.
TERMINAL_ERROR_RES = (
    re.compile(r'No running shell found'),
    re.compile(r"'[^']+' is not recognized as an internal or external command"),
    re.compile(r'Connection refused'),
    re.compile(r'No such process'),
)

#: "Command exited with return code N" — failure when N != 0.
_EXIT_CODE_RE = re.compile(r'Command exited with return code (\d+)')

#: pytest FAILED banner (a line like "FAILED path::Test::test_x").
_FAILED_BANNER_RE = re.compile(r'(?m)^\s*FAILED\s+\S+::\S+')

#: Python traceback header — a failing output for any tool that raises an
#: exception (code_interpreter, etc.) but prints no exit code / FAILED banner.
_TRACEBACK_RE = re.compile(r'\bTraceback \(most recent call last\)')

#: Output patterns that indicate a *failing* tool result (used to exclude
#: successful stable-output streaks from Layer 1). A pair whose output matches
#: none of these is considered a success and cannot form a Layer 1 run.
_FAILURE_OUTPUT_RES = (
    re.compile(r'Command exited with return code [1-9]'),
    re.compile(r'No running shell found'),
    re.compile(r'is not recognized as an internal or external command'),
    re.compile(r'(?m)^\s*FAILED\s+\S+::\S+'),
    _TRACEBACK_RE,
    re.compile(r'^\s*(Error|Exception)\s*:', re.M),
)

#: Generic error indicators (exception class names at line start). Used by the
#: Layer 1 generic branch to distinguish failing from successful byte-identical
#: outputs for NON-shell tools. Conservative: only well-known exception/errno
#: prefixes — a bare "Error" word in prose does not qualify.
_GENERIC_ERRNO_RE = re.compile(r'\[Errno \d+\]')
_GENERIC_ERROR_LINE_RE = re.compile(r'[A-Za-z_][\w.]*(?:Error|Exception)\b')


def _is_failing_output(content: str) -> bool:
    """True if the output looks like a failing tool result (non-zero exit,
    terminal error, FAILED banner, traceback or leading Error/Exception line)."""
    return any(rx.search(content) for rx in _FAILURE_OUTPUT_RES)


def _is_generic_error_output(content: str) -> bool:
    """True if the output carries a generic exception/errno indicator (used to
    tell failing from successful byte-identical outputs in Layer 1's generic
    branch, which covers non-shell tools).

    Conservative by design: the first alternative requires the error word at
    line start, so prose like "no errors were found" does not qualify.
    """
    if _GENERIC_ERRNO_RE.search(content):
        return True
    for line in content.splitlines():
        if _GENERIC_ERROR_LINE_RE.match(line.lstrip()):
            return True
    return False

#: Semantic targets: quoted filter phrases (≥3 chars), .py paths, nodeid:: targets.
_TARGET_RE = re.compile(r'"([^"]{3,})"|(\S+\.py\S*)|([\w.]+::[\w.:]+)')

#: Window size in messages (matches the legacy detector's window).
_WINDOW_SIZE = 40


# ── Message normalization helpers ────────────────────────────────────────────

def _as_dict(m) -> dict:
    """Normalize a message to dict form (handles Message objects and dicts).

    ``Message.model_dump()`` defaults to exclude_none=True and does not raise
    for valid messages, so the manual-attribute fallback below only guards
    against non-schema duck-typed message objects.
    """
    if isinstance(m, dict):
        return m
    if hasattr(m, 'model_dump'):
        try:
            return m.model_dump()
        except (AttributeError, TypeError):
            pass
    return {
        ROLE: getattr(m, 'role', ''),
        'content': getattr(m, 'content', ''),
        'name': getattr(m, 'name', None),
        'function_call': getattr(m, 'function_call', None),
    }


def _text_of(content) -> str:
    """Extract plain text from a message content (handles multimodal lists).

    ContentItem items are either dicts ({"type": "text", "text": ...}) or
    schema.ContentItem objects ({'text': ...}); both shapes are supported.
    """
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                text = item.get('text') or ''
            else:
                text = getattr(item, 'text', None) or ''
            parts.append(str(text))
        return ' '.join(p for p in parts if p)
    return str(content or '')


def _fc_info(m: dict):
    """Return (tool_name, args_json_str) for a function_call message, else None."""
    fc = m.get('function_call')
    if not fc:
        return None
    if isinstance(fc, dict):
        name = fc.get('name') or ''
        args = fc.get('arguments', '')
    else:
        name = getattr(fc, 'name', '') or ''
        args = getattr(fc, 'arguments', '') or ''
    return str(name), (args if isinstance(args, str) else json.dumps(args))


# ── FUNCTION output normalization ───────────────────────────────────────────

#: Security verdict prefix ("APPROVED:"/"AUTO-APPROVED:"/"REJECTED:") — system noise; the status sentence after it (exit-code info) must survive.
_VERDICT_BANNER_RE = re.compile(r'^(?:AUTO-)?(?:APPROVED|REJECTED):\s*', re.M)

#: "(elapsed 12.3s)" markers appended by shell.py / shell_cmd.py — vary on every call.
_ELAPSED_MARKER_RE = re.compile(r'\s*\(elapsed \d+(?:\.\d+)?s\)')

#: "Completed in 12.3 s (" prefix from ⟨shell_cmd completed⟩ async messages — elapsed figure varies per call.
_COMPLETED_IN_RE = re.compile(r'Completed in \d+(?:\.\d+)? s \(')

#: "Security Justification: <prose>" block — regenerated every call, no loop signal; the whole paragraph is dropped. Continuation lines are consumed ONLY while they do not look like a section marker (STDOUT/STDERR/Output:) or a pytest FAILED banner — swallowing one would destroy Layer 2's TESTFAIL class.
#: BUG_0039: the approver-supplied "Auto-Approval Reason (...)" line is regenerated on every approval too — strip it with the same rule so it cannot survive normalization as a varying line and weaken Layer 1 loop detection. The label always appears as a single line (message assembly emits one f-string), so the alternation matches the label line only.
#: The label branch is built from APPROVER_REASON_LABEL (the shared constant used by all five emitter sites in file_operations.py) so the regex can never drift out of sync with what the emitters actually print. re.escape keeps the pattern valid even if the label text ever changes.
_SECURITY_JUST_RE = re.compile(
    r'(?m)^Security Justification:[^\n]*'
    r'(?:\n(?!\s*$)(?!(?:STDOUT|STDERR|Output):)(?!FAILED\s)[^\n]*)*'
    rf'|^{re.escape(APPROVER_REASON_LABEL)}[^\n]*'
)

#: Spillover/truncation notices — char count and saved path vary per run.
_TRUNCATION_NOTICE_RE = re.compile(
    r'(?m)^\s*\[(?:TRUNCATED|SPILL FILE TRUNCATED)[^\n]*\]\s*$'
    r'|^\s*\[\.\.\. \d+ chars omitted \.\.\.\]\s*$'
)

#: ISO 8601 timestamps — system-injected in log-style outputs, vary on every line.
_ISO_TIMESTAMP_RE = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?')


def _normalize_output(content: str) -> str:
    """Strip KNOWN system-injected noise from a FUNCTION (tool reply) content.

    Conservative by design — only KNOWN wrapper formats are removed; genuine
    output differences (error messages, test results, stdout) MUST survive.
    In particular:
      * "APPROVED: Command exited with return code 1." → the verdict prefix is
        dropped but "Command exited with return code 1." survives, so
        ``_fail_class`` still extracts EXIT:1;
      * a line that merely CONTAINS "(elapsed 5s)" in genuine output keeps the
        surrounding text — only the parenthesized marker itself is removed.
    """
    if not content:
        return ''
    s = _VERDICT_BANNER_RE.sub('', content)
    s = _ELAPSED_MARKER_RE.sub('', s)
    s = _COMPLETED_IN_RE.sub('Completed in (', s)
    s = _SECURITY_JUST_RE.sub('', s)
    s = _TRUNCATION_NOTICE_RE.sub('', s)
    s = _ISO_TIMESTAMP_RE.sub('', s)
    # Collapse whitespace runs (dropped blocks leave blank-line gaps that would
    # break byte-identity), then restore line structure for patterns that are
    # line-anchored (e.g. the pytest FAILED banner regex): a dropped wrapper
    # block must not glue two lines together and hide a line-start marker.
    s = ' '.join(s.split())
    return re.sub(r' (?=FAILED\s)', '\n', s)


# ── Pair extraction ─────────────────────────────────────────────────────────

def _extract_pairs(
    messages: List[Union[dict, Message]],
) -> List[Tuple[int, int, str, str, str]]:
    """Extract ``(fc_idx, func_idx, tool_name, args_json, output_text)`` pairs.

    Index semantics (CRITICAL for pop_count correctness): ``fc_idx`` and
    ``func_idx`` are ABSOLUTE indices into the full ``messages`` list (not
    window-relative). The FUNCTION message is NOT guaranteed to sit at
    ``fc_idx + 1`` — intervening assistant prose / user / system messages can
    separate an FC from its output, so both indices are stored explicitly and
    pop_count is computed from ``func_idx``.

    Interleaved non-FC messages are ignored when pairing (this defeats
    Sample 1's "prose shield"). Outputs are normalized at extraction time so
    both layers operate on noise-stripped content only.

    Pairing is FIFO: parallel tool calls appear in the conversation as
    consecutive ASSISTANT function_call messages followed by their FUNCTION
    outputs in the same execution order, so every FC waits in a queue and each
    output pairs with the oldest pending call. A single pending slot would
    silently drop all but the first parallel call.
    """
    if not messages:
        return []

    window_start = max(0, len(messages) - _WINDOW_SIZE)
    pairs: List[Tuple[int, int, str, str, str]] = []
    pending: deque = deque()  # queue of (fc_idx, name, args)

    for i in range(window_start, len(messages)):
        m = _as_dict(messages[i])
        role = m.get(ROLE) or ''
        if role == ASSISTANT:
            info = _fc_info(m)
            if info:
                pending.append((i, info[0], info[1]))
        elif role == FUNCTION:
            if pending:
                fc_idx, name, args = pending.popleft()
                pairs.append((fc_idx, i, name, args,
                              _normalize_output(_text_of(m.get('content', '')))))

    return pairs


# ── Layer 1 helpers ─────────────────────────────────────────────────────────

def _norm_action(tool_name: str, args_json: str) -> Optional[str]:
    """Normalize a function_call to a comparable action string.

    shell_cmd control directives reduce to ``shell_cmd:<directive>:<tool_id>``;
    other calls use canonical sorted-keys JSON with volatile keys dropped.
    Returns None if the args cannot be parsed (call is skipped by Layer 1).
    """
    try:
        args = json.loads(args_json) if isinstance(args_json, str) else dict(args_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(args, dict):
        return None

    if tool_name == 'shell_cmd':
        cmd = args.get('command', '')
        if isinstance(cmd, str) and cmd in SHELL_DIRECTIVES:
            return f"shell_cmd:{cmd}:{args.get('tool_id', '')}"

    cleaned = {k: v for k, v in args.items() if k not in VOLATILE_ARG_KEYS}
    return f"{tool_name}:{json.dumps(cleaned, sort_keys=True, ensure_ascii=False)}"


def _is_terminal_output(content: str) -> bool:
    """True if the output matches a terminal-error signature."""
    return any(rx.search(content) for rx in TERMINAL_ERROR_RES)


#: Error markers that make an otherwise stable output "noisy" — repeated
#: identical outputs containing these are treated as live/progressive state,
#: not a stuck loop (protects read_file-style retries and error-retry cycles).
#: High-precision forms only: bare words like "Error" in prose must NOT trigger
#: this, or detection would be suppressed on benign stable outputs.
_NOISY_OUTPUT_MARKERS = (
    _TRACEBACK_RE,
    re.compile(r'(?m)^\s*(Error|Exception)\s*:\s*\S'),
)


def _is_noisy_output(content: str) -> bool:
    """True if the output carries error markers (likely live/progressive state)."""
    return any(rx.search(content) for rx in _NOISY_OUTPUT_MARKERS)


# ── Layer 2 helpers ─────────────────────────────────────────────────────────

def _core_command(args_json: str) -> Optional[str]:
    """Pipe-stripped core command of a shell_cmd call (first segment before |)."""
    try:
        args = json.loads(args_json) if isinstance(args_json, str) else dict(args_json)
    except (json.JSONDecodeError, TypeError):
        return None
    cmd = args.get('command', '') if isinstance(args, dict) else ''
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    return cmd.split('|')[0].strip()


def _targets(args_json: str) -> frozenset:
    """Semantic target set of a command: quoted filters, .py paths, nodeids."""
    try:
        args = json.loads(args_json) if isinstance(args_json, str) else dict(args_json)
    except (json.JSONDecodeError, TypeError):
        return frozenset()
    cmd = args.get('command', '') if isinstance(args, dict) else ''
    if not isinstance(cmd, str):
        return frozenset()
    found = set()
    for m in _TARGET_RE.finditer(cmd):
        found.add(m.group(1) or m.group(2) or m.group(3))
    return frozenset(found)


#: Timeout patterns — code_interpreter and shell_cmd both produce these on timeout.
# BUG_0027: code_interpreter now emits honest, kind-aware messages (wall-clock vs
# silence/IOPub idle). Match the core phrases leniently so minor rewording or the
# optional "Timeout: " prefix doesn't break TIMEOUT classification again.
_TIMEOUT_RES = (
    re.compile(r'Code execution exceeded the \d+-second(?:\s+wall[- ]clock)?\s+time limit'),
    re.compile(r'Code execution stalled: the kernel produced no output'),
    re.compile(r'ERROR: Command timed out after \d+ seconds'),
)

def _fail_class(content: str) -> Optional[str]:
    """Classify a tool output as a failure, or None if not a classifiable failure.

    Returns one of ``EXIT:<n>`` (n≠0), ``NOOUT``, ``TESTFAIL``, ``TRACEBACK``, ``TIMEOUT``.
    The TRACEBACK class covers tools that raise an exception without printing an
    exit code or FAILED banner (e.g. code_interpreter) — the key guard for the
    generic Layer 2 path, which must only chain on genuinely failing outputs.
    TIMEOUT covers code_interpreter/shell_cmd timeout messages where the tool
    itself reports the timeout (not a traceback or exit code).
    """
    m = _EXIT_CODE_RE.search(content)
    if m and int(m.group(1)) != 0:
        return f"EXIT:{m.group(1)}"
    if not content.strip():
        return 'NOOUT'
    if _FAILED_BANNER_RE.search(content):
        return 'TESTFAIL'
    if _TRACEBACK_RE.search(content):
        return 'TRACEBACK'
    if any(rx.search(content) for rx in _TIMEOUT_RES):
        return 'TIMEOUT'
    return None


# ── Trailing-run scans ──────────────────────────────────────────────────────

def _layer1_trailing_run(
    pairs: List[Tuple[int, int, str, str, str]], min_stable: int = 5
) -> Optional[Tuple[str, int]]:
    """Layer 1: trailing run of ≥min_stable same normalized-action pairs where
    each output is byte-identical to the previous OR both match a terminal-error
    signature. Only FAILING outputs form runs — successful identical streaks
    (e.g. repeated identical read_file) are not loops. Returns
    (reason, pair_start_index_in_pairs) or None."""
    if len(pairs) < min_stable:
        return None

    run_end = len(pairs) - 1  # index of last pair in the run (== last pair overall)
    prev_action = _norm_action(pairs[run_end][2], pairs[run_end][3])
    if prev_action is None:
        return None
    prev_out = pairs[run_end][4]

    # A trailing run only forms on FAILING outputs. Two ways an output counts
    # as failing (conservative, to protect successful identical streaks such as
    # repeated read_file of the same file):
    #   * primary: matches _FAILURE_OUTPUT_RES (exit codes, terminal signatures,
    #     FAILED banner, traceback, leading Error:/Exception: line)
    #   * generic: carries a generic exception/errno indicator
    #     (_GENERIC_ERROR_RES) — covers non-shell tools like read_file returning
    #     "FileNotFoundError: ..." repeatedly.
    def _failing(content: str) -> bool:
        return _is_failing_output(content) or _is_generic_error_output(content)

    if not _failing(prev_out):
        # The last pair succeeded — no trailing failing/stable run exists.
        return None
    run_start = run_end

    i = run_end - 1
    while i >= 0:
        action = _norm_action(pairs[i][2], pairs[i][3])
        out = pairs[i][4]
        if action != prev_action:
            break
        # Successful outputs (e.g. identical successful read_file streaks) can
        # never form a run.
        if not _failing(out) or not _failing(prev_out):
            break
        # Byte-identical clean outputs count directly (generic branch — this is
        # what catches non-shell tools with repeated identical errors). Noisy
        # outputs (traceback / Error: banners — likely live/progressive state)
        # must instead both match a terminal-error signature.
        if out != prev_out or _is_noisy_output(out) or _is_noisy_output(prev_out):
            if not (_is_terminal_output(out) and _is_terminal_output(prev_out)):
                break
        run_start = i
        prev_out = out
        i -= 1

    run_len = run_end - run_start + 1
    if run_len < min_stable:
        return None

    reason = (
        f"tool-call loop: stable/terminal output — action '{prev_action}' repeated "
        f"{run_len} times with identical or terminal-error outputs"
    )
    return reason, run_start


def _layer2_trailing_run(
    pairs: List[Tuple[int, int, str, str, str]], min_fuzzy: int = 6,
    sim_threshold: float = TOOL_LOOP_SIM_THRESHOLD
) -> Optional[Tuple[str, int]]:
    """Layer 2: trailing run of ≥min_fuzzy same-tool failing pairs whose cores are
    near-duplicate (similarity ≥sim_threshold) and share an identical failure class.
    Any pair from a different tool (or with an unclassifiable / differently-classed
    output) breaks the run. Returns (reason, pair_start_index_in_pairs) or None.

    SCOPE: ALL tools. The "core" of a call is what we compare for near-duplication:
      * shell_cmd — the pipe-stripped core command (``_core_command``), plus an
        ADDITIONAL identical-target-set gate (``_targets``). This is the original,
        byte-for-byte behavior and is preserved exactly.
      * every other tool — the canonical args JSON with volatile keys dropped
        (the same cleaning ``_norm_action`` applies). No target gate: for non-shell
        tools the near-duplicate core + identical failure class are sufficient, and
        a legitimate multi-target run (e.g. iterating over distinct files) is
        protected because its cores differ enough to fall below sim_threshold.

    The similarity gate, failure-class gate and same-tool gate apply to BOTH paths;
    only the core derivation and the target-set gate differ."""
    if len(pairs) < min_fuzzy:
        return None

    last = pairs[-1]
    is_shell = last[2] == 'shell_cmd'
    fail_cls = _fail_class(last[4])
    if fail_cls is None:
        return None
    # Derive the comparable core (and, for shell_cmd only, its target set).
    if is_shell:
        core = _core_command(last[3])
        tgts = _targets(last[3])
        if core is None:
            return None
    else:
        core = _norm_action(last[2], last[3])
        tgts = None
        if core is None:
            return None

    run_end = len(pairs) - 1
    run_start = run_end
    i = run_end - 1
    while i >= 0:
        name, args_json, out = pairs[i][2], pairs[i][3], pairs[i][4]
        if name != last[2]:
            break
        fc = _fail_class(out)
        if fc is None or fc != fail_cls:
            break
        if is_shell:
            c = _core_command(args_json)
            t = _targets(args_json)
            if c is None or t != tgts:
                break
        else:
            c = _norm_action(name, args_json)
            if c is None:
                break
        sim = SequenceMatcher(None, c, core).ratio()
        if sim < sim_threshold:
            break
        run_start = i
        i -= 1

    run_len = run_end - run_start + 1
    if run_len < min_fuzzy:
        return None

    if is_shell:
        reason = (
            f"tool-call loop: near-duplicate failing command — tool '{last[2]}' invoked "
            f"{run_len} times with similar commands, identical targets and failure class {fail_cls}"
        )
    else:
        reason = (
            f"tool-call loop: near-duplicate failing call — tool '{last[2]}' invoked "
            f"{run_len} times with similar arguments and failure class {fail_cls}"
        )
    return reason, run_start


# ── Public API ──────────────────────────────────────────────────────────────

def detect_tool_loop(
    messages: List[Union[dict, Message]],
    min_stable: int = 5,
    min_fuzzy: int = 6,
    sim_threshold: float = TOOL_LOOP_SIM_THRESHOLD,
) -> Optional[Tuple[str, int]]:
    """Detect tool-call loops invisible to the exact contiguous matcher.

    Args:
        messages: Full conversation history (list of dicts or Message objects).
        min_stable: Layer 1 threshold — trailing pairs with stable/terminal outputs.
        min_fuzzy: Layer 2 threshold — trailing near-duplicate failing pairs.
        sim_threshold: Layer 2 core-command similarity floor (difflib ratio).

    Returns:
        ``(reason, pop_count)`` if a tool-call loop is detected, else ``None``.
        ``pop_count`` follows the same convention as :func:`detect_exact_loop`:
        number of messages to remove from the end so that ONE occurrence of the
        trailing run remains (i.e., keep the first pair of the run — its FC and
        FUNCTION output plus any interleaved prose belonging to that iteration
        — and drop everything after).

    Scope: both layers cover all tools. Layer 2 uses a shell_cmd-specific core +
    target-set gate for shell commands, and a generic canonical-args core (no
    target gate) for every other tool.

    Example:
        info = detect_tool_loop(messages)
        if info:
            reason, pop_count = info
            logger.warning(f"Tool-call loop: {reason}, rolling back {pop_count} msgs")
    """
    pairs = _extract_pairs(messages)
    if len(pairs) < min_stable:
        return None

    hit = _layer1_trailing_run(pairs, min_stable)
    if not hit:
        hit = _layer2_trailing_run(pairs, min_fuzzy, sim_threshold)
    if not hit:
        return None

    reason, pair_start = hit
    # pop_count from the FUNCTION index of the first pair in the run (absolute
    # into the full messages list): dropping everything after it leaves exactly
    # one occurrence of the run — the first pair plus any prose between its FC
    # and output. Using fc_idx + 2 here would be wrong when prose intervenes.
    func_idx = pairs[pair_start][1]
    pop_count = len(messages) - (func_idx + 1)
    return reason, max(pop_count, 0)
