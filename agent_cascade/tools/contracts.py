"""Typed inter-agent response contracts.

A per-call opt-in: when ``call_agent(expect="<agent_class>")`` is used, the
sub-agent's final text is validated against that agent's output schema. Validation
is deliberately lightweight — extract one JSON block from free text and do
``isinstance`` checks on the schema dataclass' declared fields. No jsonschema
dependency, no global setting; when the caller omits ``expect`` nothing here runs.
"""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional, Tuple, Type, get_type_hints

# A fenced ```json ... ``` block, or a bare trailing JSON object. The fenced form is
# matched first so a JSON example inside prose does not shadow the real result.
_FENCE_RE = re.compile(r'```(?:json)?\s*(\{.*?\})\s*```', re.DOTALL)
_BARE_RE = re.compile(r'(\{.*\})', re.DOTALL)


@dataclass
class CoderOutput:
    files_changed: list
    tests_passed: int = 0
    tests_failed: int = 0
    summary: str = ''


@dataclass
class ReviewerOutput:
    verdict: str
    findings: list = field(default_factory=list)


@dataclass
class ResearcherOutput:
    plan_path: str = ''
    findings: list = field(default_factory=list)


@dataclass
class SecurityGuardOutput:
    verdict: str  # REQUIRED: 'approve' | 'deny' (consumer normalizes; anything else = ambiguous)
    justification: str = ''


@dataclass
class SkillAdvisorOutput:
    verdict: str  # REQUIRED: 'approve' | 'deny' | 'ambiguous'
    reason: str = ''
    recommended_skills: list = field(default_factory=list)
    task_notes: str = ''
    suggestion_action: str = ''
    suggestion_hint: str = ''
    retry_task: str = ''


@dataclass
class CompressorOutput:
    summary: str  # REQUIRED (empty summary is a hard failure, mirroring the marker parser)
    caption: str = ''


@dataclass
class CompactionReviewOutput:
    is_pass: bool  # REQUIRED
    missing_items: list = field(default_factory=list)


@dataclass(frozen=True)
class AgentContract:
    """What a given agent class is expected to return / be given.

    ``output_schema`` is a dataclass type used to validate the agent's final text;
    ``required_task_fields`` / ``payload_keys`` are reserved for future caller-side
    checks and are not enforced in v1.
    """
    agent_class: str
    required_task_fields: Tuple[str, ...] = ()
    output_schema: Optional[Type] = None
    payload_keys: Tuple[str, ...] = ()


CONTRACTS: dict[str, AgentContract] = {
    'coder': AgentContract(
        agent_class='coder',
        required_task_fields=('task',),
        output_schema=CoderOutput,
        payload_keys=('files_changed',),
    ),
    'reviewer': AgentContract(
        agent_class='reviewer',
        required_task_fields=('task',),
        output_schema=ReviewerOutput,
        payload_keys=(),
    ),
    'researcher': AgentContract(
        agent_class='researcher',
        required_task_fields=('task',),
        output_schema=ResearcherOutput,
        payload_keys=(),
    ),
    'security': AgentContract(
        agent_class='security',
        required_task_fields=('task',),
        output_schema=SecurityGuardOutput,
        payload_keys=(),
    ),
    'skill_advisor': AgentContract(
        agent_class='skill_advisor',
        required_task_fields=('task',),
        output_schema=SkillAdvisorOutput,
        payload_keys=(),
    ),
    'compressor': AgentContract(
        agent_class='compressor',
        required_task_fields=('task',),
        output_schema=CompressorOutput,
        payload_keys=(),
    ),
    'compaction_reviewer': AgentContract(
        agent_class='compaction_reviewer',
        required_task_fields=('task',),
        output_schema=CompactionReviewOutput,
        payload_keys=(),
    ),
}


def _extract_json_block(response_text: str) -> Optional[str]:
    """Return the raw JSON text of the last plausible block in ``response_text``, or None."""
    if not response_text:
        return None
    fenced = _FENCE_RE.findall(response_text)
    if fenced:
        return fenced[-1]
    bare = _BARE_RE.search(response_text)
    return bare.group(1) if bare else None


def _check_type(value: Any, expected_type: Any) -> bool:
    """Best-effort field type check, mapping common annotations to runtime types."""
    # list[int] etc. collapse to list for our purposes.
    origin = getattr(expected_type, '__origin__', None)
    if origin is not None:
        return isinstance(value, origin)
    if expected_type is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type is str:
        return isinstance(value, str)
    try:
        return isinstance(value, expected_type)
    except TypeError:
        # Non-runtime type (e.g. Optional[...] with typing origins) — accept.
        return True


def validate_response(response_text: str, schema: Type) -> Tuple[bool, str, Any]:
    """Validate ``response_text`` against ``schema`` (a dataclass type).

    Returns ``(valid, error_message, parsed_data)``. On success the third element is an
    instance of ``schema``; on failure it is ``None`` and ``error_message`` explains why.
    """
    raw = _extract_json_block(response_text)
    if raw is None:
        return False, 'no JSON block found', None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return False, f"JSON parse error: {exc}", None
    if not isinstance(data, dict):
        return False, 'top-level JSON is not an object', None

    fields = getattr(schema, '__dataclass_fields__', None)
    if not fields:
        return False, f"schema {getattr(schema, '__name__', schema)} is not a dataclass", None

    # PEP 563 makes fld.type a string; resolve real types for isinstance checks.
    hints = get_type_hints(schema)

    missing = [name for name, fld in fields.items()
               if name not in data and fld.default is dataclasses.MISSING
               and fld.default_factory is dataclasses.MISSING]
    if missing:
        return False, f"missing required fields: {', '.join(sorted(missing))}", None

    for name, fld in fields.items():
        if name not in data:
            continue  # optional field absent — allowed
        if not _check_type(data[name], hints.get(name, fld.type)):
            return False, f"field '{name}' has wrong type (expected {getattr(hints.get(name, fld.type), '__name__', fld.type)}, got {type(data[name]).__name__})", None

    parsed = schema(**{name: data[name] for name in fields if name in data})
    return True, '', parsed


def schema_fields_text(schema: Type) -> str:
    """Human-readable field list for a re-prompt message."""
    fields = getattr(schema, '__dataclass_fields__', {})
    hints = get_type_hints(schema)
    parts = []
    for name, fld in fields.items():
        ftype = hints.get(name, fld.type)
        required = fld.default is dataclasses.MISSING and fld.default_factory is dataclasses.MISSING
        parts.append(f"{name}: {getattr(ftype, '__name__', ftype)}{'' if required else ' (optional)'}")
    return ', '.join(parts) or '(no fields)'


def build_reprompt(schema: Type) -> str:
    """The bounded re-prompt injected when a contract validation fails on the first attempt."""
    return ('Your last response did not match the expected output schema. Please re-emit your '
            f'result as a JSON block with the required fields: {schema_fields_text(schema)}')
