"""Lightweight behavioral anomaly detection — no LLM in the detection loop."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional
import re
import logging

from agent_cascade.debug_protocol import stuck_trigger_message

logger = logging.getLogger(__name__)


class AnomalyType(Enum):
    SEMANTIC_LOOP = 'semantic_loop'
    GOAL_DRIFT = 'goal_drift'
    HALLUCINATION = 'hallucination'
    STUCK = 'stuck'


class InterventionTier(Enum):
    WARN = 'warn'
    PAUSE_AND_REDIRECT = 'pause_and_redirect'
    TERMINATE_AND_ESCALATE = 'terminate_and_escalate'


@dataclass
class AnomalySignal:
    instance_name: str
    anomaly: AnomalyType
    confidence: float  # 0.0-1.0
    evidence: str
    suggested_action: str  # InterventionTier value; overwritten by __post_init__
    protocol_hint: str = ''  # Optional debugging protocol to inject; empty when unused

    def __post_init__(self):
        # Auto-select tier from confidence (the suggested_action argument is a
        # placeholder; tier is derived so callers never set an inconsistent value).
        if self.confidence > 0.8:
            self.suggested_action = InterventionTier.TERMINATE_AND_ESCALATE.value
        elif self.confidence >= 0.6:
            self.suggested_action = InterventionTier.PAUSE_AND_REDIRECT.value
        else:
            self.suggested_action = InterventionTier.WARN.value


@dataclass
class _TurnRecord:
    """Per-turn data the monitor tracks."""
    turn_index: int
    tool_calls: list = field(default_factory=list)  # [{name, args, ...}]
    file_touches: list = field(default_factory=list)  # file paths touched
    exceptions: list = field(default_factory=list)  # [(type, msg_prefix), ...]
    final_message: str = ''  # agent's last message text


# Hard cap on retained turns per instance (bounded memory). Not configurable by
# design — it is a safety ceiling, not a tuning knob.
_MAX_TURNS_PER_INSTANCE = 20


class BehavioralMonitor:
    """Passive observer: reads turn data, fires anomaly signals. No execution control."""

    def __init__(self, thresholds: Optional[dict] = None):
        t = thresholds or {}
        self._loop_window = t.get('loop_window', 5)
        self._loop_threshold = t.get('loop_touch_count', 3)
        self._drift_window = t.get('drift_window', 3)
        self._drift_jaccard = t.get('drift_jaccard_min', 0.2)
        self._stuck_window = t.get('stuck_window', 6)
        self._stuck_threshold = t.get('stuck_count', 3)
        self._hallucination_lookback = t.get('hallucination_lookback', 5)
        self._task_keywords: dict = {}  # instance_name -> keyword set
        self._turns: dict = {}  # instance_name -> turn history

    def set_task_keywords(self, instance_name: str, task_text: str):
        """Extract keywords from the task string (first 20 content words)."""
        words = re.findall(r'\b[a-zA-Z_]{3,}\b', task_text.lower())
        stop = {
            'the', 'and', 'for', 'with', 'this', 'that', 'from', 'into', 'when', 'then',
            'each', 'every', 'some', 'any', 'all', 'not', 'but', 'you', 'your', 'our',
            'their', 'has', 'have', 'had', 'was', 'were', 'will', 'would', 'can', 'could',
            'should', 'shall', 'may', 'might', 'must', 'need', 'needs', 'want', 'wants',
            'try', 'tries', 'using', 'use', 'used', 'make', 'makes', 'made', 'let', 'lets',
            'get', 'gets', 'got', 'new', 'old', 'first', 'last', 'next', 'prev',
        }
        kept = [w for w in words if w not in stop]
        self._task_keywords[instance_name] = set(kept[:20])

    def on_turn(self, instance_name: str, turn_data: dict) -> list:
        """Called after each agent turn. Returns 0+ anomaly signals."""
        record = self._parse_turn(turn_data)
        history = self._turns.setdefault(instance_name, [])
        history.append(record)
        # Keep only the last _MAX_TURNS_PER_INSTANCE turns per instance (bounded memory).
        if len(history) > _MAX_TURNS_PER_INSTANCE:
            del history[:-_MAX_TURNS_PER_INSTANCE]

        signals = []
        if self._detect_semantic_loop(instance_name, history):
            signals.append(self._make_signal(
                instance_name, AnomalyType.SEMANTIC_LOOP, 0.8,
                f"File touched >= {self._loop_threshold}x in last {self._loop_window} turns",
            ))
        if self._detect_goal_drift(instance_name, history):
            signals.append(self._make_signal(
                instance_name, AnomalyType.GOAL_DRIFT, 0.7,
                'Tool-call targets unrelated to task keywords',
            ))
        if self._detect_hallucination(instance_name, history):
            signals.append(self._make_signal(
                instance_name, AnomalyType.HALLUCINATION, 0.85,
                'Claims success without evidence (no test run or file write in recent turns)',
            ))
        if self._detect_stuck(instance_name, history):
            signal = self._make_signal(
                instance_name, AnomalyType.STUCK, 0.8,
                f"Same exception >= {self._stuck_threshold}x in last {self._stuck_window} turns",
            )
            signal.protocol_hint = stuck_trigger_message(self._max_exception_count(history))
            signals.append(signal)
        return signals

    def reset(self, instance_name: str):
        """Clear history for an instance (on termination/restart)."""
        self._turns.pop(instance_name, None)
        self._task_keywords.pop(instance_name, None)

    # --- Detectors ---

    def _detect_semantic_loop(self, name: str, history: list) -> bool:
        """Same file touched >= N times in the last W turns."""
        window = history[-self._loop_window:]
        if len(window) < self._loop_threshold:
            return False
        touch_counts: dict = {}
        for rec in window:
            for f in rec.file_touches:
                touch_counts[f] = touch_counts.get(f, 0) + 1
        return any(c >= self._loop_threshold for c in touch_counts.values())

    def _detect_goal_drift(self, name: str, history: list) -> bool:
        """Jaccard similarity between task keywords and last-W-turns tool targets < threshold."""
        task_kw = self._task_keywords.get(name)
        if not task_kw:
            return False
        window = history[-self._drift_window:]
        if len(window) < self._drift_window:
            return False
        for rec in window:
            turn_kw = set()
            for tc in rec.tool_calls:
                for arg_val in tc.get('args', {}).values():
                    if isinstance(arg_val, str):
                        turn_kw.update(re.findall(r'\b[a-zA-Z_]{3,}\b', arg_val.lower()))
            if turn_kw:
                jaccard = len(task_kw & turn_kw) / len(task_kw | turn_kw)
                if jaccard < self._drift_jaccard:
                    return True
        return False

    def _detect_hallucination(self, name: str, history: list) -> bool:
        """Agent claims success but no test/file-write evidence in last N turns."""
        if not history:
            return False
        last = history[-1]
        claim_patterns = re.compile(
            r'\b(tests?\s+pass(ed|ing)?|fixed|resolved|all\s+green|completed|done|shipped)\b',
            re.IGNORECASE,
        )
        if not claim_patterns.search(last.final_message):
            return False
        window = history[-self._hallucination_lookback:]
        has_evidence = False
        for rec in window:
            for tc in rec.tool_calls:
                tool_name = tc.get('name', '')
                if tool_name == 'shell_cmd':
                    cmd = tc.get('args', {}).get('command', '')
                    if re.search(r'pytest|test|python.*\.py', cmd):
                        has_evidence = True
                elif tool_name in ('edit_file', 'write_file', 'code_interpreter'):
                    has_evidence = True
        return not has_evidence

    def _max_exception_count(self, history: list) -> int:
        """Highest repeat count of any (exc_type, msg_prefix) in the stuck window."""
        window = history[-self._stuck_window:]
        exc_counts: dict = {}
        for rec in window:
            for exc_type, msg_prefix in rec.exceptions:
                key = (exc_type, msg_prefix)
                exc_counts[key] = exc_counts.get(key, 0) + 1
        return max(exc_counts.values()) if exc_counts else 0

    def _detect_stuck(self, name: str, history: list) -> bool:
        """Same exception type + message prefix >= N times in last W turns."""
        window = history[-self._stuck_window:]
        if len(window) < self._stuck_threshold:
            return False
        return self._max_exception_count(history) >= self._stuck_threshold

    # --- Helpers ---

    def _make_signal(self, name, anomaly, confidence, evidence) -> AnomalySignal:
        return AnomalySignal(
            instance_name=name,
            anomaly=anomaly,
            confidence=confidence,
            evidence=evidence,
            suggested_action='',  # overwritten by __post_init__ from confidence
        )

    def _parse_turn(self, turn_data: dict) -> _TurnRecord:
        """Extract structured data from raw turn_data dict."""
        return _TurnRecord(
            turn_index=turn_data.get('turn_index', 0),
            tool_calls=turn_data.get('tool_calls', []),
            file_touches=turn_data.get('file_touches', []),
            exceptions=turn_data.get('exceptions', []),
            final_message=turn_data.get('final_message', ''),
        )
