"""Durable fleet snapshot — read-only envelope writer.

Captures every instance in the active stack (active, sleeping and idle alike) as
ONE versioned JSON envelope: a **manifest of references** to each instance's
existing JSONL log (path + message count + offset), NOT a copy of the messages.
The per-instance fields are the "S" (serialize) rows of the instance-state
inventory in the ticket; transient/live handles are deliberately excluded.

The envelope is read-only with respect to the fleet: it copies state out and
never mutates instances or pool dicts. The only side effect is the KV save for
the *actively-streaming* set (decision 1), which writes server-side KV state but
leaves no in-memory fleet state behind (``set_label=False``).

This module now carries the whole stack-swap stack: capture + write (S1/S2),
restore (S3), park/activate swap (S4), and stack operations (S5). See the
``S3`` / ``S4`` / ``S5`` section banners below for each area's entry points.

All behaviour is gated behind ``settings.ENABLE_STACK_SWAP`` (default on); with
the flag off ``capture_fleet_snapshot`` is a no-op and returns None, so legacy
single-session behavior is untouched.
"""

# ── Design-protocol shorthand (decoder) ─────────────────────────────────────────
# Tokens used in docstrings/comments throughout this module, derived from the
# stack-swap design doc and its review:
#
#   S3 / S4 / S5   — Phase numbers: S3 = restore, S4 = park/activate swap, S5 = stack operations
#   M2             — "all-or-nothing" invariant: validate BEFORE any pool mutation
#   M3             — Clock projection: wall↔monotonic conversion for captured timestamps
#   M4             — Async drain: kill_all + executor shutdown per instance
#   M5             — Two-phase capture: Phase 1 under locks, Phase 2 file I/O after release
#   M6             — Swap latch: running turns wind down at their next boundary
#   D-CONTINUE     — Rehydration strategy: re-block parents on children, re-seed call graph
#   D-GRACE        — Grace window: bounded wait for inflight turns before force-halt
#   D-KILLED       — Force-halt: discard wedged turns, write standard killed-tool-result
#   OQ2            — Open question 2: message ordering only (no sender/timestamp preserved)
#   R5             — Token-cadence gate: _token_last_warn_past carried RAW (not projected)
#   m2             — No-thread-handle invariant: restore never reads/writes pool threads
#   m4             — 409 rejection: ActiveStackDeletionError for the active stack
# ============================================================================

from __future__ import annotations

import hashlib
import json
from agent_cascade.log import _AppLoggerProxy
import os
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

if TYPE_CHECKING:  # pragma: no cover - annotation-only
    from agent_cascade.session_file import SessionFile

from agent_cascade import settings
from agent_cascade.compression.forensics import compress_phase

logger = _AppLoggerProxy()

#: Schema this writer emits and that readers accept.
CURRENT_SCHEMA_VERSION = '1.0.0'
#: Oldest readable schema (no migrations exist yet).
MINIMUM_READABLE_VERSION = '1.0.0'


class SnapshotIntegrityError(Exception):
    """Fail-closed restore refusal: referenced log missing/truncated/mismatched,
    or envelope structurally unfit for rehydration. Raised ONLY by restore-path
    validators, never by capture. S4 rollback guard catches this type."""


class ActiveStackDeletionError(Exception):
    """Refusal to delete the currently-active stack.

    Raised by :func:`delete_stack` when ``stack_id`` equals the persisted
    ``active_stack_id`` (``config/session_state.json``) — deleting the live stack
    would pull it out from under the running fleet. The REST layer maps this to
    HTTP 409 Conflict; the caller must park or swap to another stack first."""


# ── Clock projection (M3) ────────────────────────────────────────────────────

def monotonic_to_wall(value: float, *, now_wall: float, now_mono: float) -> float:
    """Project a process-local monotonic timestamp onto wall-clock epoch seconds.

    ``value == 0.0`` is the "never set" sentinel used by several instance clocks
    (e.g. ``_last_force_compress_time``); it is returned unchanged so a restore
    can re-invert it to ``0.0`` rather than a bogus epoch.
    """
    if not value:
        return value
    return now_wall - now_mono + value


def wall_to_monotonic(value: float, *, now_wall: float, now_mono: float) -> float:
    """Exact mirror of ``monotonic_to_wall`` (M3 inversion).

    ``mono = now_mono - (now_wall - value)`` — algebraically ``now_mono + (value - now_wall)``.
    Sentinel parity REQUIRED: falsy input (``0.0`` = "never happened") returns
    unchanged — otherwise ``0.0`` inverts to a meaningless epoch-relative value.
    """
    if not value:
        return value
    return now_mono - (now_wall - value)


# ── Dataclasses ──────────────────────────────────────────────────────────────


class ParkState(str, Enum):
    """BUG_0483 (§9.1): the QPL park state — ONE durable classification per member.

    ``REISSUE``: the restore driver must re-enter this member's turn (pending ledger
    ops, a dangling tail, or truncated at the park barrier). ``IDLE_PARKED``: the
    member parks quiescent; the driver skips it. ``str``-mixin so the persisted value
    is a plain JSON string; the default keeps older/flag-off envelopes quiescent.
    """

    IDLE_PARKED = 'idle_parked'
    REISSUE = 'reissue'


@dataclass
class InstanceSnapshot:
    """One instance's restorable fields plus a *reference* to its log.

    ``log`` is a manifest entry, not a body copy: the JSONL is the single source
    of truth for message content. ``kv`` is ``None`` for every non-streaming
    instance (decision 1).
    """

    identity: Dict[str, Any]
    clocks: Dict[str, Any]
    log: Dict[str, Any]
    state: Dict[str, Any]
    compression: Dict[str, Any]
    system_prompt: Dict[str, Any]
    token_counters: Dict[str, Any]
    budget: Dict[str, Any]
    loop_detection: Dict[str, Any]
    mcp: Dict[str, Any]
    memory_hints: Dict[str, Any]
    llm_override: Dict[str, Any]
    kv: Optional[Dict[str, Any]] = None
    #: BUG_0483 (§9.1): the QPL park state — ``'reissue'`` when the restore driver must
    #: re-enter this member's turn, ``'idle_parked'`` when it parks quiescent. Default
    #: ``'idle_parked'`` → older/flag-off envelopes load quiescent.
    park_state: str = ParkState.IDLE_PARKED.value
    #: BUG_0483 (§9.1): the pending-op ledger — one entry per unresolved operation the
    #: member carried at park: ``async_tool`` (re-dispatchable open tool calls),
    #: ``call_agent_child`` (open call_agent edges), ``approval``
    #: (popped at park capture). Each carries ``resolved_on_restore`` (False at capture;
    #: the driver sets True after resolving — the A6 consume-once mark, persisted with
    #: the envelope). Empty when the member parks quiescent.
    pending_op_ledger: List[Dict[str, Any]] = field(default_factory=list)

    #: Ordered ``json_key == attribute name`` pairs — SINGLE SOURCE OF TRUTH shared
    #: by ``to_dict`` (emits in this order) and ``from_dict`` (reads in this order).
    #: Add a restorable field = add the dataclass annotation above + one name in
    #: ``_REQUIRED_FIELDS`` (or ``_FIELDS`` if optional); never edit the two method
    #: bodies in lockstep. The last entry (``kv``) is optional; the rest are
    #: required, so a missing one raises ``KeyError`` on restore.
    _REQUIRED_FIELDS = (
        'identity', 'clocks', 'log', 'state', 'compression', 'system_prompt',
        'token_counters', 'budget', 'loop_detection', 'mcp', 'memory_hints',
        'llm_override',
    )
    _FIELDS = _REQUIRED_FIELDS + (
        'kv', 'park_state', 'pending_op_ledger',
    )
    #: The freeze-the-stack fields. ``to_dict`` OMITS them while the dual gate is off
    #: so flag-off envelopes stay byte-identical to the pre-freeze payload; ``from_dict``
    #: always reads them (with defaults) so older/flag-off envelopes load unchanged.
    _FREEZE_FIELDS = (
        'park_state', 'pending_op_ledger',
    )

    def to_dict(self) -> Dict[str, Any]:
        gate_on = settings.park_exact_preservation_active()
        return {
            name: getattr(self, name) for name in self._FIELDS
            if gate_on or name not in self._FREEZE_FIELDS
        }

    @classmethod
    def from_dict(cls, raw: dict) -> 'InstanceSnapshot':
        """Reconstruct from a ``to_dict`` payload (exact key mirror of ``_FIELDS``)."""
        if not isinstance(raw, dict):
            raise TypeError('InstanceSnapshot.from_dict expects a dict')
        _validate_state_block(raw['state'])
        data = {name: raw[name] for name in cls._REQUIRED_FIELDS}   # strict: KeyError on missing
        data['kv'] = raw.get('kv')                                  # optional: defaults to None
        # BUG_0483 QPL fields: absent on older/flag-off envelopes -> defaults (quiescent,
        # empty ledger), so an older snapshot loads unchanged (its resume info is lost —
        # the old marker/freeze fields are deleted, §10). park_state is validated against
        # the enum values so a garbage string never fires a driver leg.
        ps = raw.get('park_state')
        data['park_state'] = (ps if ps in (ParkState.IDLE_PARKED.value, ParkState.REISSUE.value)
                              else ParkState.IDLE_PARKED.value)
        ledger = raw.get('pending_op_ledger')
        data['pending_op_ledger'] = ([dict(op) for op in ledger if isinstance(op, dict)]
                                     if isinstance(ledger, list) else [])
        return cls(**data)


@dataclass
class PoolStateSnapshot:
    """Pool-level, per-stack state the fleet cannot be re-formed without.

    ``active_stack`` is the ordered ``[(name, nest_depth), ...]`` stack identity;
    ``blocking_calls`` records the parent→child ``call_agent`` waiting edges
    captured from the live ``active_stack`` + parent links (D-CONTINUE), so a
    restore can re-block parents on their children rather than park everything.
    ``message_queues`` holds plain message strings (the live queue type carries
    no sender/timestamp, so those are not preserved — only ordering, OQ2).
    """

    active_stack: List[List[Any]] = field(default_factory=list)
    children: Dict[str, List[str]] = field(default_factory=dict)
    blocking_calls: List[Dict[str, str]] = field(default_factory=list)
    message_queues: Dict[str, List[str]] = field(default_factory=dict)
    halted_instances: List[str] = field(default_factory=list)
    compression_halted: List[str] = field(default_factory=list)
    terminated_instances: List[str] = field(default_factory=list)
    instance_summaries: Dict[str, str] = field(default_factory=dict)

    #: Ordered ``json_key == attribute name`` pairs — SINGLE SOURCE OF TRUTH shared
    #: by ``to_dict`` (emits in this order) and ``from_dict`` (reads in this order).
    #: Add a field = add the dataclass annotation above + one name here; never edit
    #: the two method bodies in lockstep. Every field carries a ``default_factory``,
    #: so ``from_dict`` lets absent keys fall through to the field default rather
    #: than duplicating that default in a per-field ``raw.get(name, <default>)``.
    _FIELDS = (
        'active_stack', 'children', 'blocking_calls', 'message_queues',
        'halted_instances', 'compression_halted', 'terminated_instances',
        'instance_summaries',
    )

    def to_dict(self) -> Dict[str, Any]:
        return {name: getattr(self, name) for name in self._FIELDS}

    @classmethod
    def from_dict(cls, raw: dict) -> 'PoolStateSnapshot':
        """Reconstruct from a ``to_dict`` payload (exact key mirror of ``_FIELDS``).
        Declared set-like fields stay ``List[str]`` (restore precomputes ``set(...)``
        locally where membership matters) — do not coerce here, or the type contract
        drifts from ``to_dict``. Absent keys fall through to the dataclass
        ``default_factory`` (a fresh ``[]``/``{}``), matching the previous per-field
        ``raw.get(name, <same default>)`` exactly."""
        if not isinstance(raw, dict):
            raise TypeError('PoolStateSnapshot.from_dict expects a dict')
        return cls(**{name: raw[name] for name in cls._FIELDS if name in raw})


@dataclass
class SnapshotEnvelope:
    snapshot_id: str
    stack_id: str
    created_at: float
    trigger: str
    instances: Dict[str, InstanceSnapshot] = field(default_factory=dict)
    pool_state: PoolStateSnapshot = field(default_factory=PoolStateSnapshot)
    # Name of the true session root captured at snapshot time. Boot-restore uses it to mark
    # exactly one instance non-dismissable; None for snapshots taken before this field existed,
    # in which case restore falls back to deriving the root from the parentless graph.
    root_instance: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'schema_version': CURRENT_SCHEMA_VERSION,
            'snapshot_id': self.snapshot_id,
            'stack_id': self.stack_id,
            'created_at': self.created_at,
            'trigger': self.trigger,
            'instances': {name: snap.to_dict() for name, snap in self.instances.items()},
            'pool_state': self.pool_state.to_dict(),
            'root_instance': self.root_instance,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> 'SnapshotEnvelope':
        """Reconstruct from a ``to_dict`` payload. Rejects a non-dict ``instances``;
        ``to_dict`` emits ``schema_version`` but this reader is fed the already
        version-validated payload, so the version is not re-checked here."""
        if not isinstance(raw, dict):
            raise TypeError('SnapshotEnvelope.from_dict expects a dict')
        instances_raw = raw['instances']
        if not isinstance(instances_raw, dict):
            raise TypeError('snapshot instances must be a dict')
        return cls(
            snapshot_id=raw['snapshot_id'],
            stack_id=raw['stack_id'],
            created_at=raw['created_at'],
            trigger=raw['trigger'],
            instances={name: InstanceSnapshot.from_dict(v) for name, v in instances_raw.items()},
            pool_state=PoolStateSnapshot.from_dict(raw['pool_state']),
            root_instance=raw.get('root_instance'),
        )


def migrate_envelope(raw: dict) -> dict:
    """Single migration entry point: return *raw* normalized to the current schema.

    v1.0.0 is the only schema in existence, so this validates the version window
    and returns the payload unchanged. Future schemas bump here, never the reader.
    """
    version = raw.get('schema_version')
    if version is None:
        raise ValueError('envelope is missing schema_version')
    if version < MINIMUM_READABLE_VERSION or version > CURRENT_SCHEMA_VERSION:
        raise ValueError(
            f'envelope schema_version {version!r} is outside the readable range '
            f'[{MINIMUM_READABLE_VERSION}, {CURRENT_SCHEMA_VERSION}]'
        )
    return raw


# ── Per-instance capture ─────────────────────────────────────────────────────

def _safe_get(obj, name: str, default: Any = None) -> Any:
    """getattr with a default; keeps capture robust against partially-built doubles.

    Not a substitute for correctness — the fields we require are read directly.
    """
    try:
        return getattr(obj, name, default)
    except Exception:  # noqa: BLE001 — defensive against exotic descriptors
        return default


def _copy_jsonable(value: Any, *, label: str = 'field') -> Any:
    """Return a JSON-safe deep copy, or ``None`` when serialization fails.

    ``None`` returned here means either the input *was* ``None`` (json round-trip
    of ``None`` is ``None``) or serialization raised — the latter is logged so a
    caller's ``or []`` fallback is never silent. Tuples become lists.
    """
    try:
        return json.loads(json.dumps(value))
    except (TypeError, ValueError) as e:
        logger.warning('[FLEET_SNAPSHOT] could not serialize %s (omitting): %s', label, e)
        return None


def _validate_state_block(block) -> None:
    """Fail-closed guard for a captured ``state`` block (S3 restore contract).

    ``_capture_instance`` always writes ``state.name`` (falling back to ``'IDLE'``),
    so a missing/None/unknown ``state`` name can only reach here from a corrupt or
    hand-edited envelope. Refusing it at load keeps :func:`restore_fleet_snapshot`
    phase-3's strict ``AgentState[snap.state['state']]`` indexing from raising a raw
    KeyError/TypeError mid-mutation; the load path surfaces it as a ``ValueError``.
    """
    from agent_cascade.agent_instance import AgentState

    if not isinstance(block, dict):
        raise ValueError('snapshot state block is missing or not a dict')
    name = block.get('state')
    if not isinstance(name, str) or name not in AgentState.__members__:
        raise ValueError(f'snapshot state block has invalid/missing state name: {name!r}')


_HASH_CACHE_MAX = 64
_hash_cache: Dict[Tuple[str, int], str] = {}


def _capture_log_reference(log_path: Optional[str]) -> Dict[str, Any]:
    """Read a log's message count, byte offset and prefix hash (single pass).

    ``offset`` is the current byte size and ``prefix_sha256`` the sha256 of exactly
    ``bytes[:offset]`` — the identity of the captured history. Counting stays the same
    (JSON dicts without ``metadata``/``event``).
    """
    ref: Dict[str, Any] = {'path': log_path, 'message_count': 0, 'offset': 0, 'prefix_sha256': ''}
    if not log_path or not os.path.exists(log_path):
        return ref
    t0 = time.perf_counter()
    count = 0
    size = 0
    digest = hashlib.sha256()
    try:
        with open(log_path, 'rb') as fb:
            for raw in fb:
                size += len(raw)
                digest.update(raw)
                line = raw.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line.decode('utf-8'))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(rec, dict) and 'metadata' not in rec and 'event' not in rec:
                    count += 1
        hexdigest = digest.hexdigest()
        ref.update(offset=size, prefix_sha256=hexdigest, message_count=count)
        if len(_hash_cache) >= _HASH_CACHE_MAX:
            _hash_cache.pop(next(iter(_hash_cache)), None)
        _hash_cache[(log_path, size)] = hexdigest
        elapsed = (time.perf_counter() - t0) * 1000
        if elapsed > 200:
            logger.info('[STACK_SWAP] log reference capture took %.0fms for %s (size=%d)',
                        elapsed, log_path, size)
    except OSError as e:
        logger.warning('[FLEET_SNAPSHOT] log reference read failed for %s: %s', log_path, e)
        ref['message_count'] = 0
        ref['offset'] = 0
        ref['prefix_sha256'] = ''
    return ref


def validate_log_reference(ref: Optional[dict]) -> Optional[str]:
    """Single source of truth for the log-integrity comparison.

    Refuse only real corruption; accept append-only growth.
    Rules (fail-closed on anything ambiguous):
      * ``ref`` has a non-empty string ``path`` and the file exists;
      * ``size >= ref['offset']`` (a shorter file was truncated -> refuse);
      * ``sha256(bytes[:offset]) == ref['prefix_sha256']`` (same history -> valid);
      * a legacy ref with no ``prefix_sha256`` (written before this change) falls back
        to the old strict ``size == offset`` + message count comparison.
    ``size > offset`` is NORMAL for a live fleet and must not refuse.
    """
    if not isinstance(ref, dict):
        return 'log reference is missing or not a dict'
    path = ref.get('path')
    if not isinstance(path, str) or not path:
        return 'log reference has no usable path'
    if not os.path.exists(path):
        return f'referenced log missing: {path}'

    try:
        st = os.stat(path)
        current_size = st.st_size
    except OSError as e:
        return f'could not stat log {path}: {e}'

    expected_offset = ref.get('offset', 0)
    if not isinstance(expected_offset, int) or expected_offset < 0:
        return f'invalid offset in log reference: {expected_offset!r}'

    if current_size < expected_offset:
        return (f'byte offset truncated for {path}: snapshot expected >= {expected_offset!r} '
                f'but on-disk size is {current_size!r}')

    prefix_sha256 = ref.get('prefix_sha256')
    if not prefix_sha256:
        # Legacy envelope without prefix_sha256: fall back to old strict comparison
        if current_size != expected_offset:
            return (f'byte offset mismatch for legacy snapshot of {path}: snapshot {expected_offset!r} '
                    f'!= on-disk {current_size!r}')
        current = _capture_log_reference(path)
        expected_count = ref.get('message_count')
        if current['message_count'] != expected_count:
            return (f'message_count mismatch for {path}: snapshot {expected_count!r} '
                    f'!= on-disk {current['message_count']!r}')
        return None

    # Cached hash check — prefix hash is append-invariant, so a hit is valid
    # even when the log has grown past the captured offset.
    cached = _hash_cache.get((path, expected_offset))
    if cached == prefix_sha256:
        return None

    # Calculate sha256 of exactly bytes[:expected_offset]
    try:
        digest = hashlib.sha256()
        bytes_read = 0
        with open(path, 'rb') as fb:
            while bytes_read < expected_offset:
                chunk = fb.read(min(65536, expected_offset - bytes_read))
                if not chunk:
                    break
                digest.update(chunk)
                bytes_read += len(chunk)
        if bytes_read != expected_offset:
            return f'failed to read {expected_offset} bytes from {path} (read {bytes_read})'
        actual_hash = digest.hexdigest()
        # Memoize for the next list/validate call (prefix hash is append-invariant).
        if len(_hash_cache) >= _HASH_CACHE_MAX:
            _hash_cache.pop(next(iter(_hash_cache)), None)
        _hash_cache[(path, expected_offset)] = actual_hash
        if actual_hash != prefix_sha256:
            return (f'prefix hash mismatch for {path}: snapshot {prefix_sha256[:12]}... '
                    f'!= on-disk {actual_hash[:12]}...')
    except OSError as e:
        return f'could not read log {path} for integrity check: {e}'
    return None


def validate_envelope_integrity(envelope: SnapshotEnvelope) -> None:
    """Refinement-4 gate, run BEFORE any pool mutation (all-or-nothing, M2).

    Iterates every instance's captured log reference and refuses on the first
    mismatch. Raises :class:`SnapshotIntegrityError` naming the offending
    instance, path, and expected-vs-actual counts; returns ``None`` on success.
    """
    for name, snap in envelope.instances.items():
        reason = validate_log_reference(snap.log)
        if reason:
            raise SnapshotIntegrityError(f'{name}: {reason}')


def _resolve_instance_log_path(pool, instance_name: str) -> Optional[str]:
    """Resolve an instance's JSONL path from the canonical logger registry.

    Same source of truth as ``child_runner._resolve_child_log_path`` (pool.instance_loggers).
    Returns None when no logger is registered (caller records count/offset 0).
    """
    try:
        loggers = getattr(pool, 'instance_loggers', None)
        if loggers is not None and hasattr(loggers, 'get'):
            inst_logger = loggers.get(instance_name)
            if inst_logger is not None:
                path = getattr(inst_logger, 'log_path', None)
                if path:
                    return str(path)
    except Exception as e:  # noqa: BLE001 — log resolution must never abort capture
        logger.debug('[FLEET_SNAPSHOT] log-path resolution failed for %s: %s', instance_name, e)
    return None


def _conversation_snapshot(instance) -> Optional[list]:
    """Torn-read-safe copy of ``instance.conversation`` under its compression lock.

    Returns ``None`` when the conversation is absent/unreadable or the read is torn —
    capture must never abort on a bad read.
    """


    conversation = getattr(instance, 'conversation', None)
    if conversation is None or not hasattr(conversation, '__iter__'):
        return None
    lock = getattr(instance, '_compression_lock', None)
    try:
        with (lock if lock is not None else nullcontext()):
            return list(conversation)
    except Exception:  # noqa: BLE001 — a torn read must not abort capture
        return None


def _answered_function_ids(msgs: list) -> set:
    """Set of ``function_id`` values already answered by a FUNCTION result in ``msgs``."""
    from agent_cascade.llm.schema import FUNCTION

    answered = set()
    for m in msgs:
        if _msg_get(m, 'role') == FUNCTION:
            fid = (_msg_get(m, 'extra') or {}).get('function_id')
            if fid:
                answered.add(fid)
    return answered


def _find_open_tool_calls(instance, *, include_call_agent: bool = False) -> List[Dict[str, Any]]:
    """Every unanswered assistant tool call in ``instance``'s conversation, in order.

    Each entry is ``{name, function_id, arguments}``. Whole-conversation scan (a tool
    batch can leave several calls unanswered); per BUG_0483 §10 it is the SOLE open-call
    scanner — the legacy trailing-only ``_find_pending_tool_call`` is deleted and its
    trailing predicate folded into :func:`_conversation_ends_dangling`. ``call_agent`` is EXCLUDED by
    default: an open ``call_agent`` is the delivery graph's edge — closed by
    :func:`agent_cascade.job_driver._append_open_call_agent_result` when the child's real
    answer arrives — not a re-dispatchable tool call; the freeze re-drive discovers those
    edges with ``include_call_agent=True``. Id-less calls are skipped (not re-dispatchable)
    and already-answered calls are skipped.
    """
    msgs = _conversation_snapshot(instance)
    if msgs is None:
        return []
    answered_ids = _answered_function_ids(msgs)
    open_calls: List[Dict[str, Any]] = []
    for m in msgs:
        if _msg_get(m, 'role') != 'assistant':
            continue
        fc = _msg_get(m, 'function_call')
        if fc is None:
            continue
        name = _msg_get(fc, 'name') or _msg_get(m, 'name')
        if name == 'call_agent' and not include_call_agent:
            continue
        fid = (_msg_get(m, 'extra') or {}).get('function_id')
        if fid is None or fid in answered_ids:
            continue
        open_calls.append({
            'name': name,
            'function_id': fid,
            'arguments': _msg_get(fc, 'arguments'),
        })
    return open_calls


def _conversation_ends_dangling(instance) -> bool:
    """True when the captured tail ends on an UNANSWERED assistant tool call (BUG_0483 §9.2).

    Folds in the legacy ``_find_pending_tool_call`` trailing predicate (deleted, §10):
    reads only the TRAILING-most assistant message — plain text means the turn finished,
    and an answered or id-less call is not dangling. ``call_agent`` tails COUNT here (a
    blocked parent's edge is a dangling tail; its resolution rides the ledger's
    ``call_agent_child`` op instead of this predicate).
    """
    msgs = _conversation_snapshot(instance)
    if msgs is None:
        return False
    answered_ids = _answered_function_ids(msgs)
    for m in reversed(msgs):
        if _msg_get(m, 'role') != 'assistant':
            continue
        fc = _msg_get(m, 'function_call')
        if fc is None:
            return False  # trailing assistant is plain text -> turn finished
        fid = (_msg_get(m, 'extra') or {}).get('function_id')
        return fid is not None and fid not in answered_ids
    return False


def _call_agent_child_name(call: dict) -> Optional[str]:
    """The ``instance_name`` a ``call_agent`` call's arguments name, or ``None``."""
    args = call.get('arguments')
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, TypeError):
            return None
    return args.get('instance_name') if isinstance(args, dict) else None


def _capture_async_tool_ops(instance) -> List[Dict[str, Any]]:
    """BUG_0483 A3 (§9.2): one ledger op per OPEN re-dispatchable tool call.

    ``kind='async_tool'`` carrying the re-dispatchable core ``{name, function_id,
    arguments}`` (the old ``open_tool_calls`` entries — the field is deleted, §10, and
    the ledger supersedes it) plus the A6 consume-once flag. ``resolved_on_restore``
    starts False; the driver sets it True after re-dispatching and the flag persists
    with the envelope, so a second driver pass never double-fires.
    """
    return [{'kind': 'async_tool', 'name': c.get('name'),
             'function_id': c.get('function_id'), 'arguments': c.get('arguments'),
             'resolved_on_restore': False}
            for c in _find_open_tool_calls(instance)]


def _trim_never_created_call(instance, call: dict) -> None:
    """BUG_0483 follow-up #3: cut the in-flight ``call_agent`` message whose child
    was never created (skill-advisor trim).

    Drops the TRAILING assistant ``call_agent`` message carrying ``call``'s
    ``function_id`` so the captured conversation ends at the last complete turn —
    a mid-conversation edge is not the trim case and is left alone. Mutates the
    live conversation under the instance's compression lock (the lock
    ``_conversation_snapshot`` reads under) and never raises: a failed trim must
    never abort capture. The append-only JSONL log is deliberately untouched (it
    is the restore source of truth and earlier envelopes' prefix hashes stay
    valid); the trimmed tail is inert after restore — no ledger op references it
    and the engine's turn-start orphan handling closes a dangling edge.
    """


    conversation = getattr(instance, 'conversation', None)
    fid = call.get('function_id')
    if conversation is None or not fid:
        return
    lock = getattr(instance, '_compression_lock', None)
    try:
        with (lock if lock is not None else nullcontext()):
            if not conversation:
                return
            tail = conversation[-1]
            if _msg_get(tail, 'role') != 'assistant':
                return
            tail_call = _msg_get(tail, 'function_call')
            if not isinstance(tail_call, dict) or tail_call.get('name') != 'call_agent':
                return
            if (_msg_get(tail, 'extra') or {}).get('function_id') != fid:
                return
            del conversation[-1]
    except Exception:  # noqa: BLE001 — a failed trim must never abort capture
        logger.debug('[FLEET_SNAPSHOT] skill-advisor trim failed for %s',
                     getattr(instance, 'instance_name', '?'), exc_info=True)


def _capture_prepared_child_ops(instance, *, trim_never_created: bool = False) -> List[Dict[str, Any]]:
    """BUG_0483 A4 (§9.3): one ledger op per OPEN ``call_agent`` the member carries.

    ``kind='call_agent_child'`` carrying the re-dispatchable ``arguments``, the
    ``function_id`` of the parent's open ``call_agent`` edge, and the A6 consume-once
    flag. The ``function_id`` lets the driver pair an op's delivery (harvested
    ``captured_result`` or a dead-child failure close) to the CORRECT open edge when
    a parent holds several ``call_agent`` calls at once. The op carries NO launch
    phase: the driver decides child liveness from the LIVE pool at drive time (a
    captured phase would be stale by definition).

    BUG_0483 follow-up (completed-but-undelivered child): when the named child EXISTS,
    has STARTED (non-empty conversation — an unstarted child's harvest would be the
    no-output placeholder, not an answer) and is QUIESCENT (turn cleanly ended:
    ``_conversation_ends_dangling`` False), its finished answer is harvested into the
    op as ``captured_result`` using the SAME harvest + validity filter the positive
    delivery uses (``job_driver._harvest_deliverable_answer``). Without it, a child
    that completed its last turn the instant the swap landed parks IDLE_PARKED (never
    re-driven) while the parent's op defers to that never-happening re-drive — both
    members strand. The driver delivers ``captured_result`` directly instead.
    Lazy import: job_driver imports this module at module level.

    BUG_0483 follow-up #3 (skill-advisor trim): when the named child was NEVER
    created — the swap landed inside the skill-advisor gate, which runs BEFORE
    ``find_or_create_instance`` — the delegation is dropped, not tracked: NO op
    is emitted (unconditional under the gate; the op-skip is what prevents the
    synthetic failure), and on the PARK path (``trim_never_created``) the
    in-flight ``call_agent`` message is trimmed from the captured conversation
    so the tail ends at the last complete turn. The trim is park-path-only on
    purpose: it mutates a LIVE conversation, and a cadence/manual/shutdown
    capture must never del a message from a running member mid-turn.
    Clean-landing caveat: in the unstamped test world the trimmed member derives
    IDLE_PARKED and the driver skips it entirely; in production the park barrier
    stamps ``_park_state_before``, so the member still derives REISSUE and takes
    a generic mid-turn kick (``park_resume`` wakes it from SLEEPING and re-runs
    the turn — NOT a call_agent re-drive, and still no synthetic failure); the
    engine's turn-start orphan handling closes the dangling edge on that turn.
    A created-then-terminated child IS still in ``pool.instances`` (terminate
    never evicts — only dismiss does), so a delegation that actually ran and
    died keeps today's capture and its real failure delivery. Gate-OFF never
    reaches this function: the op stays uncaptured and the conversation
    untrimmed, byte-identical to before.
    """
    from agent_cascade.job_driver import _harvest_deliverable_answer

    pool = getattr(instance, '_pool_ref', None)
    ops = []
    for c in _find_open_tool_calls(instance, include_call_agent=True):
        if c.get('name') != 'call_agent':
            continue
        child_name = _call_agent_child_name(c)
        child = (pool.get_instance(child_name)
                 if pool is not None and child_name else None)
        if child_name and child is None:
            # Trim is park-path-only: it mutates the LIVE conversation, so a
            # cadence/manual/shutdown capture (pop_approvals False) must never
            # del a message from a running member. The op-skip (continue) stays
            # unconditional under the gate — it is read-only and is what
            # prevents the synthetic failure on every capture path.
            if trim_never_created:
                _trim_never_created_call(instance, c)
            continue
        op = {'kind': 'call_agent_child', 'arguments': c.get('arguments'),
              'function_id': c.get('function_id'),
              'resolved_on_restore': False}
        if (child is not None and not getattr(child, 'is_terminated', False)
                and _conversation_snapshot(child)
                and not _conversation_ends_dangling(child)):
            answer = _harvest_deliverable_answer(pool, child, child_name)
            if answer:
                op['captured_result'] = answer
        ops.append(op)
    return ops


def _capture_approval_op(instance) -> Optional[Dict[str, Any]]:
    """BUG_0483 A2 (§9.2): atomically pop this member's pending approval at PARK capture.

    The pop (under the operation_manager's lock) IS the consumption — the pending store
    must not leak across stacks, and the restore re-dispatch of the member's tool call
    recreates a FRESH verdict cycle server-side (the old captured rid was
    observability-only). The ledger entry carries ONLY the keys with a reader —
    ``request_id``, plus the verdict when it already landed before the pop (AFK
    auto-reject) — with ``resolved_on_restore=True`` so the driver's consume-once skips
    it. The audit payload (tool name/args/description/preview/timestamp) is
    deliberately NOT persisted: the pop is the effect, and the ledger rides the park
    envelope — dead payload is dead weight. ``None`` when no approval is pending (the
    common case) or the pool exposes no operation_manager.
    """
    pool = getattr(instance, '_pool_ref', None)
    op_manager = getattr(pool, 'operation_manager', None)
    if op_manager is None or not hasattr(op_manager, 'pop_parked_approval'):
        return None
    try:
        popped = op_manager.pop_parked_approval(getattr(instance, 'instance_name', None))
    except Exception:  # noqa: BLE001 — capture must never abort on approval-store errors
        return None
    if not popped:
        return None
    op = {'kind': 'approval', 'request_id': popped.get('request_id'),
          'resolved_on_restore': True}
    if popped.get('resolved_before_pop'):
        # The verdict already landed before the pop (AFK auto-reject): carry it so the
        # ledger records what the store held at park time.
        op['resolved_before_pop'] = True
        op['approved'] = popped.get('approved')
        op['outcome_reason'] = popped.get('outcome_reason')
    return op


def _is_transient_security_instance(instance, *, has_children: bool = False) -> bool:
    """True for a transient Security advisor (``Security_guard`` / ``Security_skilladvisor``).

    A Security turn is a per-request verdict, not durable session work: after a park the
    caller that needed it is re-driven from its ledger and (if the tool call is still
    open) re-dispatches through a FRESH approval + check. Re-issuing the interrupted
    advisor turn with a generic kick would answer a request that no longer exists and can
    strand the warm instance, so a park lands it IDLE_PARKED/warm and the QPL driver
    never drives it (BUG_0494).

    A Security-class instance that DELEGATES (has ``call_agent`` children) is not a
    per-request advisor — it carries durable session work and its open edges must keep
    the normal REISSUE contract. ``has_children`` is supplied by the capture (from the
    pool's children map); ``_child_instances`` is the live fallback for direct callers.
    """
    if getattr(instance, 'agent_class', None) != 'Security':
        return False
    if has_children or getattr(instance, '_child_instances', None):
        return False
    return True


def _capture_instance(
    instance,
    *,
    now_wall: float,
    now_mono: float,
    log_ref: Dict[str, Any],
    kv_block: Optional[Dict[str, Any]],
    display_name: str,
    birth_stamp: Optional[str],
    pop_approvals: bool = False,
    has_children: bool = False,
) -> InstanceSnapshot:
    """Assemble one :class:`InstanceSnapshot` from an already-queried instance.

    Scalar/string fields are read live here: they are CPython-atomic single reads
    and any value is a coherent point-in-time snapshot, so no lock is needed for a
    read-only writer. The KV endpoint config is the one field set that can change
    under the instance ``_state_lock``; it is therefore frozen in Phase 1 via
    :func:`_kv_config_snapshot` and passed in as a coherent ``kv_block``. S3 restore
    must still re-validate it against the live endpoint (fail-closed backstop), never
    trust it blind.
    """
    # NOTE: block/key layout hand-kept in lock-step with _instantiate_instance
    # (restore side) — add/rename a persisted field in BOTH or keys drift. Guarded by
    # test_every_captured_field_key_is_read_back_at_restore.
    identity = {
        'instance_name': instance.instance_name,
        'agent_class': instance.agent_class,
        'parent_instance': _safe_get(instance, 'parent_instance'),
        'nest_depth': _safe_get(instance, '_nest_depth', 0),
        'display_name': display_name,
        'birth_stamp': birth_stamp,
    }
    clocks = {
        'created_at': monotonic_to_wall(instance.created_at, now_wall=now_wall, now_mono=now_mono),
        'last_activity': monotonic_to_wall(instance.last_activity, now_wall=now_wall, now_mono=now_mono),
        'system_started_at': _safe_get(instance, 'system_started_at'),
        # kv_birth_ts is a wall-clock 'YYYYMMDD_HHMMSS' string (the per-session KV key birth
        # TS) — verbatim, NOT projected. Restored verbatim in _instantiate_instance so a
        # rehydrated instance keeps the SAME KV save key and the arm guard arms, not refuses.
        'kv_birth_ts': _safe_get(instance, 'kv_birth_ts'),
        # Per-instance prompt-cache routing key — verbatim, NOT projected. Restored in
        # _instantiate_instance so a rehydrated instance keeps the same backend cache key.
        'prompt_cache_key': _safe_get(instance, 'prompt_cache_key'),
    }
    # BUG_0483 (§10): the pre-park stamp (_park_state_before, written by the park
    # primitives AND the run-loop swap gate) is now swap-gated because it feeds live
    # instance predicates (_blocking_edges, the park_state derivation, the harvest
    # guard) — so the ENVELOPE read stays freeze-gated: flag-off envelopes keep the
    # legacy live-state value byte-identical. Absent stamp -> live state (legacy).
    _pre_park_state = (_safe_get(instance, '_park_state_before', None)
                       if settings.park_exact_preservation_active() else None)
    _state_obj = _pre_park_state if _pre_park_state is not None else _safe_get(instance, 'state')
    state = {
        'state': getattr(_state_obj, 'name', _state_obj) if _state_obj is not None else 'IDLE',
        'is_terminated': bool(_safe_get(instance, 'is_terminated', False)),
        'terminated_reason': _safe_get(instance, '_terminated_reason'),
        'restricted_shell': bool(_safe_get(instance, 'restricted_shell', False)),
        # Auto effort mode (BUG_0413): per-dispatch notch override + its 0..1 score. None when
        # the feature was inert for this run; _safe_get keeps older doubles (no fields) clean.
        'effort_level_override': _safe_get(instance, 'effort_level_override', None),
        'auto_effort_score': _safe_get(instance, 'auto_effort_score', None),
    }
    compression = {
        'compression_summary': _safe_get(instance, 'compression_summary'),
        'force_compress_count': _safe_get(instance, '_force_compress_count', 0),
        'force_compress_fail_streak': _safe_get(instance, '_force_compress_fail_streak', 0),
        'last_force_compress_time': monotonic_to_wall(
            _safe_get(instance, '_last_force_compress_time', 0.0), now_wall=now_wall, now_mono=now_mono),
        'last_force_compress_fail_at': monotonic_to_wall(
            _safe_get(instance, '_last_force_compress_fail_at', 0.0), now_wall=now_wall, now_mono=now_mono),
        # R6: carry the KV-save cooldown clock (None = never saved, preserved by
        # the falsy-sentinel guards) so a rehydrated instance keeps its window.
        'last_kv_save_ts': monotonic_to_wall(
            _safe_get(instance, '_last_kv_save_ts', None), now_wall=now_wall, now_mono=now_mono),
    }
    system_prompt = {
        'system_prompt_frozen': bool(_safe_get(instance, '_system_prompt_frozen', False)),
        'system_prompt_initialized': bool(_safe_get(instance, '_system_prompt_initialized', False)),
    }
    token_counters = {
        'last_actual_token_count': _safe_get(instance, '_last_actual_token_count', 0),
        'allocated_max_input_tokens': _safe_get(instance, '_allocated_max_input_tokens', 0),
        'current_turn': _safe_get(instance, '_current_turn', 0),
        'turn_consumed': bool(_safe_get(instance, '_turn_consumed', False)),
    }
    budget = {
        'max_turns': _safe_get(instance, 'max_turns'),
        'token_budget': _safe_get(instance, 'token_budget', 0),
        'budget_unit': _safe_get(instance, 'budget_unit', 'turns'),
        'token_warned_50': bool(_safe_get(instance, '_token_warned_50', False)),
        'token_warned_90': bool(_safe_get(instance, '_token_warned_90', False)),
        'token_final_fired': bool(_safe_get(instance, '_token_final_fired', False)),
        'token_last_warn_past': _safe_get(instance, '_token_last_warn_past', 0),
    }
    loop_detection = {
        'loop_rollback_count': _safe_get(instance, '_loop_rollback_count', 0),
        'suppress_loop_detection_next_turn': bool(_safe_get(instance, '_suppress_loop_detection_next_turn', False)),
        'fuzzy_warn_armed': bool(_safe_get(instance, '_fuzzy_warn_armed', True)),
        'fuzzy_warn_last_turn': _safe_get(instance, '_fuzzy_warn_last_turn', -10**9),
        'fuzzy_escalation_armed': bool(_safe_get(instance, '_fuzzy_escalation_armed', False)),
    }
    mcp = {
        'discovered_mcp_tools': _copy_jsonable(_safe_get(instance, '_discovered_mcp_tools', []), label='mcp.discovered') or [],
        'unloaded_mcp_tools': _copy_jsonable(_safe_get(instance, '_unloaded_mcp_tools', []), label='mcp.unloaded') or [],
        'mcp_unload_seq': _safe_get(instance, '_mcp_unload_seq', 0),
    }
    memory_hints = {
        'memories_read': _copy_jsonable(sorted(_safe_get(instance, '_memories_read', set())), label='memory.memories_read') or [],
        'skill_hint_counts': _copy_jsonable(_safe_get(instance, '_skill_hint_counts', {}), label='memory.skill_hint_counts') or {},
        'last_memory_hint_turn': _safe_get(instance, '_last_memory_hint_turn', -1),
        'last_skill_hint_turn': _safe_get(instance, '_last_skill_hint_turn', -1),
    }
    llm_override = {'generate_cfg_override': _copy_jsonable(_safe_get(instance, '_generate_cfg_override'), label='llm_override')}

    # BUG_0483 (§9.2): QPL pending-op ledger + park_state derivation — derived from the
    # conversation and the live stores ONLY (the marker trio is deleted, §10). The single
    # "was live at the barrier" trace is _park_state_before (stamped by the park
    # primitives and the run-loop swap gate). REISSUE when the member carries pending
    # ops, ends on a dangling tail, or was truncated at the barrier; IDLE_PARKED for a
    # quiescent member. Approval pop is PARK-path only (pop_approvals): cadence/manual
    # captures must never steal a live approval.
    park_state = ParkState.IDLE_PARKED.value
    pending_op_ledger: List[Dict[str, Any]] = []
    if settings.park_exact_preservation_active():
        pending_op_ledger = _capture_async_tool_ops(instance)
        # BUG_0483 follow-up #3: the never-created-child trim mutates the LIVE
        # conversation, so it is PARK-path only (``pop_approvals`` is the park-path
        # marker — park force-halts every in-flight turn before capture, and
        # cadence/manual captures must never mutate a running member), mirroring the
        # approval-pop guard below. Off-path captures keep the op and the tail as-is.
        pending_op_ledger.extend(
            _capture_prepared_child_ops(instance, trim_never_created=pop_approvals))
        if pop_approvals:
            approval_op = _capture_approval_op(instance)
            if approval_op is not None:
                pending_op_ledger.append(approval_op)
        if _is_transient_security_instance(instance, has_children=has_children):
            # BUG_0494: a transient Security advisor is never a resume member. Its
            # in-flight verdict belongs to an approval that park already cancelled, and
            # the caller re-mints a fresh check on re-dispatch. Drop the ledger and land
            # the warm instance IDLE so it stays reuse-eligible (an IDLE entry on the
            # captured stack would trip the system-agent reuse gate) and the driver never
            # kicks it with a generic turn.
            pending_op_ledger = []
            park_state = ParkState.IDLE_PARKED.value
            if not state.get('is_terminated'):
                state['state'] = 'IDLE'
        else:
            # BUG_0566: REISSUE must be gated on a mid-turn-at-capture signal — the mere
            # presence of a pending-op ledger is NOT a resume signal. _find_open_tool_calls
            # scans the WHOLE conversation, so a quiescent IDLE member carrying one stale
            # orphan tool-call (a lost FUNCTION-result record) yielded a single async_tool
            # op and was misclassified REISSUE — then re-driven on boot-restore, violating
            # the design (only RUNNING members auto-continue; an IDLE member stays idle).
            # A genuine mid-turn signal is: the park barrier stamp (_park_state_before), a
            # dangling conversation tail (a committed-but-unfinished turn), OR a pending op
            # on a member whose captured state was itself mid-turn. The stamp and dangling
            # legs stay unconditional, so stamped leaves / blocked parents keep deriving
            # REISSUE byte-for-byte (running->auto-continue preserved). A pinned running
            # member whose in-flight call_agent was trimmed (skill-advisor) has a clean
            # tail + empty ledger + no stamp, so it stays IDLE_PARKED as before.
            _mid_state = state['state'] in ('RUNNING', 'SLEEPING', 'COMPLETING')
            _stamped = getattr(instance, '_park_state_before', None) is not None
            if _stamped or _conversation_ends_dangling(instance) or (
                    pending_op_ledger and _mid_state):
                park_state = ParkState.REISSUE.value
            else:
                park_state = ParkState.IDLE_PARKED.value
                if pending_op_ledger:
                    # Demoted to quiescent: drop the stale async_tool ops left by the
                    # whole-conversation scan. Phase 5f's killed-close (restore side) is
                    # SKIPPED whenever an async_tool op survives — so a leftover op would
                    # keep the orphan open and 400 the next LLM call. Clearing it lets the
                    # orphan close normally with a standard killed-result on restore.
                    pending_op_ledger = [
                        op for op in pending_op_ledger
                        if not (isinstance(op, dict) and op.get('kind') == 'async_tool')
                    ]

    return InstanceSnapshot(
        identity=identity,
        clocks=clocks,
        log=log_ref,
        state=state,
        compression=compression,
        system_prompt=system_prompt,
        token_counters=token_counters,
        budget=budget,
        loop_detection=loop_detection,
        mcp=mcp,
        memory_hints=memory_hints,
        llm_override=llm_override,
        kv=kv_block,
        park_state=park_state,
        pending_op_ledger=pending_op_ledger,
    )


def _kv_config_snapshot(instance) -> Dict[str, Any]:
    """Freeze the KV endpoint config under the instance ``_state_lock`` (Phase 1).

    ``_last_endpoint_config`` is written under that lock during endpoint allocation,
    so reading it unlocked can capture a partially-updated config. Capturing it inside
    the lock guarantees the recorded block is internally coherent. Deep-copied so no
    live object is aliased.
    """

    lock = getattr(instance, '_state_lock', None)
    with lock if lock else nullcontext():
        cfg = _copy_jsonable(_safe_get(instance, '_last_endpoint_config'), label='kv.endpoint_cfg') or {}
    return {
        'endpoint_cfg': cfg,
    }


def _is_streaming(pool, instance, endpoint_cfg: Dict[str, Any], *,
                  retain_cell: bool = False) -> bool:
    """True when ``instance`` is in the actively-streaming set (decision 1).

    A KV save can only capture a session the engine still has live, so the instance
    must either be mid-stream right now (its stream owns the engine's current session)
    or be an instance the engine still holds (:attr:`retain_cell` — its session is the
    freshest one and is exactly what the snapshot wants to resume from).

    ``state_save_enabled`` plus a resolvable endpoint is NOT sufficient: the endpoint
    resolver returns the instance's cached/effective endpoint whether or not it is
    generating, so idle siblings and callers blocked on a child both look "streaming".
    Saving them writes a session the engine no longer has (its KV is stale by the next
    turn) and, on a shared concurrency-1 slot, races the live stream's KV.
    ``instance_llm_in_flight`` is the canonical live-stream predicate, so an abandoned
    stream whose reader has already finished is not mistaken for an active one.
    """
    from agent_cascade.state_ops import is_state_save_capable, resolve_held_endpoint
    from agent_cascade.utils.streaming import instance_llm_in_flight

    if not is_state_save_capable(endpoint_cfg):
        return False
    if retain_cell:
        # Its stream ended on this endpoint (the permit is already released, so the
        # slot resolver need not answer); the engine still retains its session cell.
        return True
    if resolve_held_endpoint(pool, instance) is None:
        return False
    return instance_llm_in_flight(instance)


def _loaded_kv_names(active_stack, instances, root_name) -> set:
    """Names whose KV the engine currently retains.

    The warm cell holds the KV of the loaded agent(s) only. After an explicit
    park/swap force-halts every in-flight stream, the engine still retains the
    session cell of whichever agent was loaded when the stack froze:

    - Non-empty ``active_stack``  -> the active leaf/leaves (deepest nest_depth).
    - Empty / root-only           -> the root (the whole fleet is idle).

    The returned set is fed to :func:`_is_streaming` as its ``retain_cell``
    argument on the explicit path, i.e. "its stream ended; the engine still
    retains its cell". Agents outside this set are cold-started (``kv=None``)
    by design, never issued a stale/racy save. The engine holds at most one
    warm cell, so in practice this is a single leaf; the set form is the
    forward-looking hedge for parallel leaves.
    """
    if not active_stack:
        return {root_name}
    max_depth = max(depth for _, depth in active_stack)
    return {name for name, depth in active_stack if depth == max_depth}


def _save_streaming_kv(instance, kv_cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Save KV for a streaming instance (no in-memory side effect) and build its block.

    Uses the existing ``save_instance_state(..., set_label=False)`` so the save is
    warm-only and no automatic restore is armed — i.e. the snapshot leaves no
    ``_state_label`` behind on the live instance. The recorded endpoint config comes
    from the Phase-1 ``kv_cfg`` freeze so it is coherent; the actual save re-reads
    authoritative config under its own lock. Recorded ``saved`` lets a restore fail
    closed.
    """
    from agent_cascade.state_ops import save_instance_state, kv_save_label

    endpoint_cfg = kv_cfg['endpoint_cfg']
    saved = False
    try:
        saved = bool(save_instance_state(instance, set_label=False,
                                         bypass_cooldown=True, bypass_min_context=True))
    except Exception as e:  # noqa: BLE001 — a save failure records saved:false, never aborts capture
        logger.info('[FLEET_SNAPSHOT] KV save failed for %s: %s', instance.instance_name, e)

    return {
        'capable': True,
        'saved': saved,
        'reason': None if saved else 'save_failed',
        'label': kv_save_label(instance),
        'endpoint_cfg': {
            'api_base': endpoint_cfg.get('api_base', ''),
            'model': endpoint_cfg.get('model', ''),
        },
    }


# ── Pool-level capture ───────────────────────────────────────────────────────

def _snapshot_string_set(pool, attr: str, *, attempts: int = 3) -> List[str]:
    """Best-effort sorted copy of a pool string set that has no single guarding lock.

    ``_halted_instances`` / ``_compression_halted`` are mutated by several code
    paths (halt/resume, session restore, pool reset) under no common lock, so taking
    a lock here would protect nothing. ``sorted()`` over a set being mutated can raise
    ``RuntimeError: Set changed size during iteration``; we retry to absorb a transient
    race and degrade to empty with a warning on persistent contention, rather than
    aborting a read-only capture.
    """
    for _attempt in range(attempts):
        try:
            return sorted(getattr(pool, attr, set()))
        except RuntimeError:
            continue  # concurrent mutation during iteration — retry
    logger.warning('[FLEET_SNAPSHOT] could not snapshot %s after %d attempts (concurrent mutation)', attr, attempts)
    return []


def _blocking_edges(instances: Dict[str, Any], active_stack: List[tuple],
                    children: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """Derive parent→child ``call_agent`` waiting edges from the active stack.

    A ``call_agent`` blocks its parent on the child's result, so a parent that is
    on the active stack *and* has a child instance also on the stack is currently
    re-blocked on that child. Grounded in the *frozen* ``instances`` copy (so no live
    pool read after the I/O phase) + ``active_stack`` membership + each child's
    ``parent_instance``; S3 re-applies them to re-form the execution graph
    (D-CONTINUE). No live handle is captured.
    """
    on_stack = {entry[0] for entry in active_stack}
    if children is None:
        # Derive parent-hood from the frozen instance copy (parent_instance links) so a
        # caller without the pool's children map still classifies a delegating Security
        # instance correctly. O(n^2) is fine: capture fleets are small.
        children = {}
        for child_name, child_inst in instances.items():
            parent_name = _safe_get(child_inst, 'parent_instance')
            if parent_name:
                children.setdefault(parent_name, []).append(child_name)
    edges: List[Dict[str, str]] = []
    for name in on_stack:
        child = instances.get(name)
        if child is None:
            continue
        parent = _safe_get(child, 'parent_instance')
        if parent and parent in on_stack:
            edges.append({'parent': parent, 'child': name})

    # BUG_0483 (§10) marker-gated second pass: a cleanly swap-broken child pops itself off
    # active_stack before capture, so the on_stack pass above emits NO parent->child edge and
    # the swap-interrupted ancestor collapses to IDLE across park/restore (the lower-branch-
    # node strand). Emit the edge from the child's parent_instance regardless of stack
    # membership, but ONLY for a child truncated at the barrier. The ONE durable
    # "was live at the barrier" trace is now ``_park_state_before`` (stamped by the park
    # primitives via _stamp_pre_park_state AND by the run-loop swap gate — the marker trio
    # is deleted). One edge feeds all three consumers: park blocked_parents, persisted
    # ps.blocking_calls, and restore Phase 5e skip_names (which keys on blocking_calls ALONE,
    # not the restored stack) → the captured ancestor survives non-IDLE.
    # Gate = ENABLE_STACK_SWAP (BUG_0471 POLISH #5): aligned with the stamp-set sites,
    # NOT SUSPEND_NESTED_CHAIN_ON_PARK. The per-child stamp check inside keeps this inert
    # off-swap. Byte-identity: inert for the synthetic tests — they never stamp, and their
    # children are on-stack (already handled by the first pass) → blocking_calls /
    # has_parent / emit_done unchanged.
    if settings.ENABLE_STACK_SWAP:
        from agent_cascade.agent_instance import AgentState
        for name, child in instances.items():
            if name in on_stack:
                continue
            # BUG_0494: a transient Security advisor's parent link is NOT a call_agent
            # waiting edge — the caller is blocked in request_user_approval, not on a
            # child answer. A phantom edge would re-block the caller RUNNING and exempt
            # it from normalization for a delegation that does not exist. Freeze-gated
            # like the rest of the QPL park classification (flag-off byte-identity).
            if (settings.park_exact_preservation_active()
                    and _is_transient_security_instance(
                        child, has_children=bool(children.get(name)))):
                continue
            # isinstance(AgentState): production stamps an AgentState or leaves None, so a
            # MagicMock double (auto-attribute) does not mint a spurious edge.
            if not isinstance(_safe_get(child, '_park_state_before', None), AgentState):
                continue
            parent = _safe_get(child, 'parent_instance')
            if parent and parent in instances and not _safe_get(instances[parent], 'is_terminated', False):
                edges.append({'parent': parent, 'child': name})
    return edges


def capture_fleet_snapshot(
    pool,
    trigger: str = 'user',
    *,
    stack_id: Optional[str] = None,
    kv_saver=None,
    retain_cell: Optional[Iterable[str]] = None,
    only_streaming: bool = False,
    pop_approvals: bool = False,
    exclude_halted: Iterable[str] = frozenset(),
) -> Optional[SnapshotEnvelope]:
    """Build a versioned fleet-snapshot envelope from the live pool.

    Two-phase by design (M5): Phase 1 copies state out under the pool's locks and
    projects clocks; the locks are released before Phase 2, which does all file
    and network I/O (log counting, log-path reads, streaming KV saves) with no
    pool lock held. Returns None when ``ENABLE_STACK_SWAP`` is off (no-op).

    Args:
        pool: The live AgentPool.
        trigger: Why the snapshot was taken ('user' default; the job system passes
            its own later — this slice has no scheduler, decision 2).
        stack_id: Stack key; defaults to the stack's root instance name.
        kv_saver: Injectable override for the per-instance KV save (defaults to
            :func:`_save_streaming_kv`). Exists so tests exercise the streaming
            path without a real autoloader; production never passes one.
        retain_cell: Instance names whose KV cell the engine still retains (the
            task-end autosave passes the finishing root). They no longer have a
            stream in flight, but their KV is the freshest retained session, so
            they are saved alongside instances that are still streaming. Only read when
            ``only_streaming`` is true.
        only_streaming: Restrict KV saves to instances that are streaming right now
            (plus ``retain_cell``). The automatic task-end save sets this. Explicit
            captures (park / Save now / shutdown / restart) leave it false but are still
            narrow: they save only the loaded set — the active leaf, or the root when the
            fleet is idle — i.e. the agents whose KV the engine actually retains. Sweeping
            the idle/blocked fleet there wrote stale sessions (400/409) and multi-GB files
            on every turn end.
        exclude_halted: Instance names to drop from the captured ``halted_instances`` /
            ``compression_halted`` sets. ``park_active_stack`` passes the names it
            force-halted THIS park (BUG_0377): that halt is transient (the run loop is
            already stopped at the swap boundary), so capturing it would re-halt the
            restored instance and reject every new turn. Defaults to empty, so boot /
            cadence autosave / ``snapshot_stack`` captures are unchanged.
    """
    if not settings.ENABLE_STACK_SWAP:
        logger.debug('[FLEET_SNAPSHOT] requested but ENABLE_STACK_SWAP is off — no-op')
        return None

    now_wall = time.time()
    now_mono = time.monotonic()

    # ── Phase 1: copy state under the pool's locks, freeze the KV triple ──────
    # Read the lock-guarded containers under their locks, then release before I/O.
    # The instance containers (instances / instance_summaries / terminated) are
    # copied here so Phase 2 iterates frozen copies across file/network I/O without
    # racing a spawn/dismiss (RuntimeError: dict changed size during iteration) or
    # saving a dismissed one. Slot resolution (resolve_held_endpoint) is read LIVE
    # at capture time by design — we want current slot state, not a stale copy.
    # _halted_instances / _compression_halted have no single guarding lock, so they
    # are snapshotted best-effort (see _snapshot_string_set), NOT under a lock.
    with getattr(pool, '_pool_lock', threading.Lock()):
        instances = dict(getattr(pool, 'instances', {}))
        terminated_instances = sorted(getattr(pool, 'terminated_instances', set()))
        instance_summaries = dict(getattr(pool, 'instance_summaries', {}))
    if not instances:
        logger.warning('[FLEET_SNAPSHOT] requested on an empty pool — writing empty envelope')
    children_lock = getattr(pool, '_children_lock', threading.Lock())
    with children_lock:
        children = {k: list(v) for k, v in getattr(pool, 'children', {}).items()}
    # active_stack is already a thread-safe defensive copy via the pool property.
    active_stack = [(name, depth) for name, depth in getattr(pool, 'active_stack', [])]
    if settings.park_exact_preservation_active():
        # BUG_0494: a transient Security advisor turn is not part of the parked session
        # state. Drop it from the captured stack so the restored warm instance is not
        # recorded as "on the active stack" (the system-agent reuse eligibility gate),
        # is not chosen as the KV loaded-leaf, and cannot become the captured stack_id.
        active_stack = [(name, depth) for name, depth in active_stack
                        if not _is_transient_security_instance(
                            instances.get(name), has_children=bool(children.get(name)))]
    queue_lock = getattr(pool, '_queue_lock', threading.Lock())
    with queue_lock:
        message_queues = {k: list(v) for k, v in getattr(pool, 'message_queues', {}).items() if v}
    # No single lock guards these sets (see _snapshot_string_set), so best-effort
    # copy with retry — NOT under _children_lock, which protects nothing here.
    # Subtract exclude_halted (BUG_0377): a park-forced halt is transient and must not
    # propagate into the restored pool, where it would wedge the restored instance.
    excluded = frozenset(exclude_halted)
    halted_instances = [n for n in _snapshot_string_set(pool, '_halted_instances')
                        if n not in excluded]
    # Defensive (belt-and-suspenders): an instance force-halted THIS park should already
    # have been excluded via halted_instances, so this subtraction is a no-op today — a
    # name can only land in _compression_halted after a COMPRESSION halt, and a name
    # freshly added to forced_new was not yet in that set (it returns was_already_halted,
    # hence is filtered upstream). Keep it so a future code path that seeds BOTH sets
    # with a transient park halt can't leak the halt into the restored pool.
    compression_halted = [n for n in _snapshot_string_set(pool, '_compression_halted')
                          if n not in excluded]
    # Freeze the KV endpoint config per instance under each instance's own _state_lock
    # (sequentially, NOT nested under _pool_lock — preserves the lock ordering).
    kv_configs = {name: _kv_config_snapshot(inst) for name, inst in instances.items()}

    from agent_cascade import agent_identity

    # ── Phase 2: I/O (log refs) and KV saves — NO pool lock held ────────────
    finished = frozenset(retain_cell or ())
    # The engine retains the KV of only the loaded agent(s). For the explicit path
    # (only_streaming=False) this is the active leaf (or the root when the fleet is
    # idle), computed from the frozen active_stack — NOT resolve_held_endpoint, which
    # resolves for blocked callers and idle siblings and so swept stale saves fleet-wide.
    # Fed as _is_streaming's retain_cell so the capable guard is preserved.
    root_name = _root_instance_name(instances)
    loaded = _loaded_kv_names(active_stack, instances, root_name)
    # One selected retained-cell set: `finished` (the task-end retain set) on the
    # streaming path, `loaded` (the active leaf/root) on the explicit path.
    selected = finished if only_streaming else loaded
    log_refs: Dict[str, Dict[str, Any]] = {}
    kv_blocks: Dict[str, Optional[Dict[str, Any]]] = {}
    for name, inst in instances.items():
        log_path = _resolve_instance_log_path(pool, name)
        log_ref = _capture_log_reference(log_path)
        # BUG_0473 P3: record the stable session_id alongside path/offset/hash so the
        # envelope↔log join (X6/X7/X8) survives a copy/rotation. Absent when no manifest
        # references this log → the envelope keeps the legacy basename-only shape.
        sid = _session_id_for_log_path(log_path)
        if sid:
            log_ref['session_id'] = sid
        log_refs[name] = log_ref
        endpoint_cfg = kv_configs[name]['endpoint_cfg']
        save_kv = _is_streaming(pool, inst, endpoint_cfg, retain_cell=name in selected)
        if save_kv:
            kv_blocks[name] = kv_saver(inst, kv_configs[name]) if kv_saver else _save_streaming_kv(inst, kv_configs[name])
        else:
            kv_blocks[name] = None

    inst_snapshots: Dict[str, InstanceSnapshot] = {}
    for name, inst in instances.items():
        display_name = agent_identity.get_display_name(inst)
        inst_snapshots[name] = _capture_instance(
            inst,
            now_wall=now_wall,
            now_mono=now_mono,
            log_ref=log_refs[name],
            kv_block=kv_blocks[name],
            display_name=display_name,
            pop_approvals=pop_approvals,
            birth_stamp=agent_identity.birth_stamp(name),
            has_children=bool(children.get(name)),
        )

    if stack_id is None:
        stack_id = active_stack[0][0] if active_stack else _root_instance_name(instances)

    pool_state = PoolStateSnapshot(
        active_stack=[[name, depth] for name, depth in active_stack],
        children=children,
        blocking_calls=_blocking_edges(instances, active_stack, children),
        message_queues=message_queues,
        halted_instances=halted_instances,
        compression_halted=compression_halted,
        terminated_instances=terminated_instances,
        instance_summaries=instance_summaries,
    )

    envelope = SnapshotEnvelope(
        snapshot_id=str(uuid.uuid4()),
        stack_id=stack_id,
        created_at=now_wall,
        trigger=trigger,
        instances=inst_snapshots,
        pool_state=pool_state,
        root_instance=_capture_root_name(instances),
    )
    return envelope


def _capture_root_name(instances: Dict[str, Any]) -> str:
    """Name of the true session root at capture time.

    Prefers the authoritative ``is_root`` marker; falls back to the legacy best-effort
    ``_root_instance_name`` (first parentless instance) when nothing is tagged, so snapshots
    of fleets minted before is_root existed still record a sensible root.
    """
    for name, inst in instances.items():
        if getattr(inst, 'is_root', False):
            return name
    return _root_instance_name(instances)


def _root_instance_name(instances: Dict[str, Any]) -> str:
    """Best-effort name of the stack's root (the parentless instance)."""
    for name, inst in instances.items():
        if not _safe_get(inst, 'parent_instance'):
            return name
    return next(iter(instances), '')


def _session_id_for_log_path(log_path) -> Optional[str]:
    """Return the immutable ``session_id`` for ``log_path`` via its session-file manifest, else ``None``.

    BUG_0473 P3: thin wrapper over :func:`agent_cascade.session_file.resolve_session_file` (the
    single rotation-aware manifest resolver — one disk read, one base). Returns ``None`` when
    nothing references the log, so callers fall back to the legacy basename join. Kept as a
    module function so the capture producer and the envelope-join helpers call it unchanged.
    """
    from agent_cascade.session_file import resolve_session_file
    sf = resolve_session_file(log_path)
    return sf.session_id if sf is not None else None


def _envelope_log_snapshots(raw, target: str, *, session_id: Optional[str] = None):
    """Yield each instance-snapshot dict in parsed envelope ``raw`` whose log matches.

    Primary key (BUG_0473 P3): the stable ``session_id`` recorded on the captured log block —
    a session's snapshots are found even after its log was copied or rotated (the basename
    changed). Fallback: the legacy ``normcase(basename(snap['log']['path'])) == target`` join,
    kept verbatim so envelopes captured before session files still
    resolve. When ``session_id`` is ``None`` (no manifest) the behavior is
    the old basename-only join.
    """
    instances = raw.get('instances') if isinstance(raw, dict) else None
    if not isinstance(instances, dict):
        return
    for snap in instances.values():
        if not isinstance(snap, dict):
            continue
        log = snap.get('log') or {}
        p = log.get('path')
        if session_id and log.get('session_id') == session_id:
            yield snap
        elif p and os.path.normcase(os.path.basename(str(p))) == target:
            yield snap


def _find_clock_carrier_for_log(pool, log_path, clock_key: str) -> Optional[str]:
    """Return ``clocks[clock_key]`` from the MOST RECENT embedded ``stack_state`` whose
    instance log reference matches ``log_path``; ``None`` if no envelope carries it.

    Raw dict reads only (no integrity validation): a corrupt or unrelated state block is
    skipped, never fatal. The match key is the log FILENAME basename plus the stable
    ``session_id`` (when a manifest references the log) — both immutable join keys,
    robust to relative-vs-absolute path spelling. Read-only.
    """
    if not log_path:
        return None
    target = os.path.normcase(os.path.basename(str(log_path)))
    if not target:
        return None
    session_id = _session_id_for_log_path(log_path)
    best_value: Optional[str] = None
    best_created = -1.0
    try:
        for _path, sf in _iter_root_session_files(pool):
            raw = sf.stack_state
            if not isinstance(raw, dict) or not raw:
                continue
            for snap in _envelope_log_snapshots(raw, target, session_id=session_id):
                value = (snap.get('clocks') or {}).get(clock_key)
                if not value:
                    continue
                try:
                    m = float(raw.get('created_at') or 0.0)
                except (TypeError, ValueError):
                    m = 0.0
                if m >= best_created:
                    best_created, best_value = m, value
    except Exception as exc:  # identity plumbing must never abort a load
        logger.debug('[IDENTITY] %s scan failed: %s', clock_key, exc)
        return None
    return best_value


def find_birth_ts_for_log(pool, log_path) -> Optional[str]:
    """Return the ``kv_birth_ts`` recorded by the MOST RECENT embedded ``stack_state`` whose
    instance log reference matches ``log_path``; ``None`` if no stack state references it
    (the caller then lets ``AgentInstance.__post_init__`` mint a fresh birth TS).

    This is the bare-log-import carrier: the JSONL is NOT a home for ``kv_birth_ts`` —
    the envelope is (E1b captures it verbatim into ``clocks``), and since BUG_0478 the
    envelope lives inside each ROOT session file's ``stack_state``. Reading it back here
    means a ``load_session_from_log`` keeps the prior session's save key instead of
    re-minting, which would orphan the prior ``<name>_<oldTS>`` KV file and force a cold
    start.
    """
    return _find_clock_carrier_for_log(pool, log_path, 'kv_birth_ts')


def find_prompt_cache_key_for_log(pool, log_path) -> Optional[str]:
    """Return the per-instance ``prompt_cache_key`` carried by the most recent matching
    embedded ``stack_state``; ``None`` when no envelope references the log (the caller
    keeps the fresh key minted by ``__post_init__``). Same bare-log-import carrier contract
    as :func:`find_birth_ts_for_log`."""
    return _find_clock_carrier_for_log(pool, log_path, 'prompt_cache_key')


@compress_phase('swap_enter')
def retire_snapshots_for_log(pool, log_path) -> int:
    """Clear the embedded ``stack_state`` of every stack whose captured log matches ``log_path``.

    An in-place JSONL rewrite (compaction / L1->L2 consolidation) changes the log's first
    bytes, so every pinned ``prefix_sha256`` for that log goes stale *by design* -- those
    states are invalidated, not corrupt. Clearing them here (one aggregate INFO line)
    means the next boot scan finds nothing unusable, while the agent still falls open to
    the full-lineage JSONL loader. KV files are untouched (KV is a cache) and the JSONL
    log itself is never modified. Best-effort: never raises into the compaction that
    triggered it.

    The match key is the log FILENAME basename plus the stable ``session_id`` -- the same
    immutable join keys :func:`find_birth_ts_for_log` uses. Embedded states are read as
    RAW dicts (no fail-closed validation), so one bad state never blocks the rest.
    """
    if not settings.ENABLE_STACK_SWAP:
        return 0
    if not log_path:
        return 0
    target = os.path.normcase(os.path.basename(str(log_path)))
    if not target:
        return 0
    session_id = _session_id_for_log_path(log_path)

    # BUG_0483 A7 (§9.5): the scan and every clear-write run as ONE locked RMW pass
    # over the pool's sessions dir, so a concurrent manifest writer (park's
    # stack_state, rotation repoint, lazy mint) cannot interleave a stale read with
    # a write and have its fields silently dropped.
    from agent_cascade.session_file import locked_session_rmw

    def _rmw() -> int:
        retired = 0
        for path, sf in _iter_root_session_files(pool):
            raw = sf.stack_state
            if not isinstance(raw, dict) or not raw:
                continue
            if not any(_envelope_log_snapshots(raw, target, session_id=session_id)):
                continue
            try:
                from datetime import datetime

                from agent_cascade.session_file import write_session_file
                sf.stack_state = {}
                sf.last_update = datetime.now().isoformat()
                write_session_file(sf, path.parent)
                retired += 1
            except Exception as exc:  # best-effort: one failure must not abort the rest
                logger.debug('[STACK_SWAP] could not retire stack_state on %s: %s', path.name, exc)
        return retired

    retired = locked_session_rmw(_sessions_dir(pool), _rmw)
    if retired:
        logger.info('[STACK_SWAP] retired %d stack_state(s) invalidated by log rewrite %s',
                    retired, log_path)
    return retired


def _restore_is_root(tagged_root: Optional[str], name: str, inst) -> bool:
    """Whether a restored instance is the session root.

    Honors the snapshot's authoritative ``root_instance`` tag when present. For legacy
    snapshots with no tag, derive the single non-dismissable root the old way (the one
    parentless instance that is neither a quick job nor a warm-reuse name), so old behavior
    is preserved rather than wrongly tagging a warm/quick zombie as root.
    """
    from agent_cascade.agent_instance import is_quick_job_instance

    if tagged_root is not None:
        return name == tagged_root
    return (not inst.parent_instance
            and not is_quick_job_instance(name)
            and name not in settings.WARM_REUSE_INSTANCE_NAMES)


def _reset_restored_warm_system_agents(pool) -> None:
    """Put restored warm-reuse system agents back into the clean, reusable shape a freshly
    seeded warm agent has, so the reuse gates (state=IDLE, cleared slot permit, conversation
    head = [system], _system_prompt_frozen=True) pass after boot-restore.

    Only warm-named, non-root, non-terminated instances are touched; ordinary restored
    instances keep whatever state the snapshot carried. The conversation head is trimmed to
    its existing system message (the byte-identical prompt prefix), and KV/prefix cache is
    left untouched. Best-effort: any instance that cannot be reset is skipped silently.
    """
    from agent_cascade.agent_instance import AgentState, is_quick_job_instance  # noqa: F401
    from agent_cascade.llm.schema import SYSTEM

    for name, inst in list(getattr(pool, 'instances', {}).items()):
        if (name not in settings.WARM_REUSE_INSTANCE_NAMES
                or getattr(inst, 'is_root', False)
                or getattr(inst, 'is_terminated', False)
                or pool.is_instance_terminated(name)):
            continue
        conv = getattr(inst, 'conversation', None)
        if not conv or getattr(conv[0], 'role', None) != SYSTEM:
            continue
        try:
            if len(conv) > 1:
                inst.rebuild_conversation([conv[0]])
            inst._system_prompt_frozen = True
            inst._slot_release = None
            inst._slot_key = None
            with inst._state_lock:
                inst.state = AgentState.IDLE
        except Exception:  # noqa: BLE001 — best-effort; leave any instance we can't reset alone
            logger.warning('[STACK_SWAP] could not reset restored warm agent %r', name, exc_info=True)


def _instantiate_instance(
    snap: InstanceSnapshot, pool, now_wall: float, now_mono: float) -> 'AgentInstance':
    """Rebuild one fresh ``AgentInstance`` from a captured ``InstanceSnapshot``.

    Split out of :func:`restore_fleet_snapshot` phase 3 so the field mapping is
    unit-testable in isolation. Every value is carried verbatim EXCEPT the monotonic
    clocks (``created_at``/``last_activity``/force-compress), which are re-projected
    from their wall-clock projection onto the restore-time origin (``now_wall`` /
    ``now_mono``). The returned instance is NOT registered — the caller places it
    under ``pool._pool_lock``. ``conversation`` stays empty here: phase 5a's
    ``_reattach_instance_log`` fills it and re-applies ``_last_actual_token_count``
    (which ``rebuild_conversation`` zeroes), so that counter is deliberately NOT set
    here.
    """
    # NOTE: this read-back layout is hand-kept in lock-step with _capture_instance
    # (the capture side) — adding/renaming a persisted field means editing BOTH so the
    # dict-key spellings stay aligned. Guarded by
    # test_every_captured_field_key_is_read_back_at_restore (same test as _capture_instance).
    from agent_cascade.agent_instance import AgentInstance, AgentState

    created = wall_to_monotonic(
        snap.clocks['created_at'], now_wall=now_wall, now_mono=now_mono)
    last_act = wall_to_monotonic(
        snap.clocks['last_activity'], now_wall=now_wall, now_mono=now_mono)
    cm = snap.compression
    tc = snap.token_counters
    inst = AgentInstance(
        instance_name=snap.identity['instance_name'],        # identity verbatim — never re-mint
        agent_class=snap.identity['agent_class'],
        conversation=[],                                     # filled by _reattach_instance_log (5a)
        max_turns=snap.budget['max_turns'],
        parent_instance=snap.identity['parent_instance'],
        display_name=snap.identity['display_name'],
        created_at=created,
        last_activity=last_act,
        compression_summary=cm.get('compression_summary'),  # BUG_0567 B.3: fail-soft — stripped manifests load as None
        latest_marker_index=-1,                              # not captured; matches load_session default
    )
    inst._pool_ref = pool
    inst._nest_depth = snap.identity['nest_depth']
    # system_started_at is a wall-clock '%Y-%m-%d %H:%M' string — verbatim, NOT
    # projected. Capture stores it in the clocks block in _capture_instance.
    inst.system_started_at = snap.clocks.get('system_started_at')
    # kv_birth_ts (per-session KV key birth TS) carried VERBATIM — a rehydrated instance is the
    # SAME continuing session, so it must keep the same kv_save_label; __post_init__ already
    # minted a fresh stamp on the new AgentInstance, so overwrite it with the captured value.
    # Fall back to the freshly minted stamp only for legacy snapshots with no kv_birth_ts.
    _carried_birth = snap.clocks.get('kv_birth_ts')
    if _carried_birth:
        inst.kv_birth_ts = _carried_birth
    # Per-instance prompt-cache key (BUG_0788) carried VERBATIM the same way; legacy
    # snapshots without it keep the fresh mint from __post_init__.
    _carried_pck = snap.clocks.get('prompt_cache_key')
    if _carried_pck:
        inst.prompt_cache_key = _carried_pck
    inst.state = AgentState[snap.state['state']]            # provisional; refined in 5b
    # Freeze-the-stack carriers: mirror the DURABLE captured resume point onto the live
    # instance so the normalization passes (which run AFTER the envelope is gone, e.g.
    # boot-restore) and the re-drive driver can key on it without re-reading the snapshot.
    # BUG_0483 (§9.1): mirror the DURABLE park_state onto the instance so the
    # normalization passes that run AFTER the envelope is gone (boot-restore) can key
    # on it (_freeze_resume_names). Gated: with the freeze gate off the attribute keeps
    # its declared default (None — an AgentInstance dataclass field, never "absent") and
    # every consumer's getattr-guard reads the default -> legacy behavior.
    if settings.park_exact_preservation_active():
        inst._park_state = snap.park_state
    inst.is_terminated = bool(snap.state['is_terminated'])
    inst._terminated_reason = snap.state['terminated_reason']
    inst.restricted_shell = bool(snap.state['restricted_shell'])
    # Auto effort mode (BUG_0413): restore override + score. .get (not _safe_get — that is
    # getattr) so snapshots written before this field existed restore None (feature inert).
    inst.effort_level_override = snap.state.get('effort_level_override')
    inst.auto_effort_score = snap.state.get('auto_effort_score')
    # Token counters carried verbatim (ints/bools, no monotonic). _last_actual_token_count
    # is deliberately NOT set here — Phase 5a's rebuild_conversation zeroes it
    # (agent_instance.py:756); it is re-applied after re-attach.
    inst._allocated_max_input_tokens = tc['allocated_max_input_tokens']
    inst._current_turn = tc['current_turn']
    inst._turn_consumed = bool(tc['turn_consumed'])
    # Budget block (max_turns already passed in ctor).
    inst.token_budget = snap.budget['token_budget']
    inst.budget_unit = snap.budget['budget_unit']
    inst._token_warned_50 = bool(snap.budget['token_warned_50'])
    inst._token_warned_90 = bool(snap.budget['token_warned_90'])
    inst._token_final_fired = bool(snap.budget['token_final_fired'])
    # _token_last_warn_past carried RAW, not projected (R5: cadence-only gate;
    # a stale value only re-fires or delays one warning).
    inst._token_last_warn_past = snap.budget['token_last_warn_past']
    # Loop detection carried verbatim (bools/ints).
    ld = snap.loop_detection
    inst._loop_rollback_count = ld['loop_rollback_count']
    inst._suppress_loop_detection_next_turn = bool(ld['suppress_loop_detection_next_turn'])
    inst._fuzzy_warn_armed = bool(ld['fuzzy_warn_armed'])
    inst._fuzzy_warn_last_turn = ld['fuzzy_warn_last_turn']
    inst._fuzzy_escalation_armed = bool(ld['fuzzy_escalation_armed'])
    # Memory hints.
    mh = snap.memory_hints
    inst._memories_read = set(mh['memories_read'])
    inst._skill_hint_counts = dict(mh['skill_hint_counts'])
    inst._last_memory_hint_turn = mh['last_memory_hint_turn']
    inst._last_skill_hint_turn = mh['last_skill_hint_turn']
    # LLM override + system-prompt frozen state, verbatim.
    inst._generate_cfg_override = snap.llm_override['generate_cfg_override']
    inst._system_prompt_frozen = bool(snap.system_prompt['system_prompt_frozen'])
    inst._system_prompt_initialized = bool(snap.system_prompt['system_prompt_initialized'])
    # Compression counters verbatim + the two projected force-compress clocks.
    inst._force_compress_count = cm['force_compress_count']
    inst._force_compress_fail_streak = cm['force_compress_fail_streak']
    inst._last_force_compress_time = wall_to_monotonic(
        cm['last_force_compress_time'], now_wall=now_wall, now_mono=now_mono)
    inst._last_force_compress_fail_at = wall_to_monotonic(
        cm['last_force_compress_fail_at'], now_wall=now_wall, now_mono=now_mono)
    inst._last_kv_save_ts = wall_to_monotonic(
        cm.get('last_kv_save_ts'), now_wall=now_wall, now_mono=now_mono)
    return inst


def _normalize_restored_run_states(pool, *, reason: str,
                                   skip_names: Optional[Set[str]] = None) -> None:
    """Normalize stale live-run states to IDLE after a restore with NO live run threads.

    RUNNING/SLEEPING/COMPLETING captured in the snapshot are stale when the run loops
    that set them were killed (boot, or a job-interruption restore whose park force-
    halted every in-flight turn); the engine's IDLE->RUNNING entry guard would reject
    the next turn and strand queued messages. TERMINATED and IDLE are kept verbatim.

    MUST run AFTER restore Phase 5d, which re-blocks parents with children still on the
    active stack back to RUNNING — normalizing before 5d would be silently undone.
    ``reason`` only labels the log line (e.g. 'boot-restore', 'job-restore').

    ``skip_names`` is the set of BLOCKED PARENTS of a parked in-flight ``call_agent``
    chain (the ancestors sitting blocked on their ``call_agent`` result). They are NOT
    stale — their open call_agent is still live on the rebuilt conversation and the
    chain resolves naturally once the leaf is re-kicked — so they are left RUNNING
    exactly as captured. Collapsing them to IDLE here would trash a patiently-waiting
    ancestor (and orphan its open call_agent). The leaf is NOT in this set (it carries
    the pending-tool-call suspension and is re-driven), so it still normalizes normally.
    """
    from agent_cascade.agent_instance import AgentState
    skip = skip_names or frozenset()
    for inst in pool.instances.values():
        with inst._state_lock:
            if inst.instance_name in skip:
                logger.debug('[FLEET_RESTORE] %s: %s kept %s (in-flight call_agent ancestor)',
                             reason, inst.instance_name, inst.state.name)
                continue
            if inst.state in (AgentState.RUNNING, AgentState.SLEEPING, AgentState.COMPLETING):
                prev = inst.state
                inst.state = AgentState.IDLE
                logger.info('[FLEET_RESTORE] %s: %s %s -> IDLE (no live run thread)',
                            reason, inst.instance_name, prev.name)


def restore_fleet_snapshot(pool, envelope: SnapshotEnvelope, *,
                           normalize_states: bool = False) -> None:
    """D-CONTINUE rehydration — THE ONLY state-mutating S3 entry point (plan §8 gate).

    Phases (fail-closed; nothing touches the pool until Phase 3 passes):
      1 gate · 2 validate+classify · 3 instantiate+register · 4 topology
      5 log re-attach + graph re-formation · 6 KV verify/arm · 7 message re-enqueue.
    Raises :class:`SnapshotIntegrityError` (log gate / name collision) BEFORE any
    mutation; returns ``None``. NEVER reads or writes ``pool._instance_threads`` or
    ``_slot_release`` (m2 invariant): the execution graph is re-seeded from captured
    ORDERING only — no live handle, thread, or Future is resurrected. No I/O runs
    under a pool lock and no pool lock is nested.

    ``normalize_states=True`` adds Phase 5e: after the graph is re-seeded, any restored
    instance left in a live-run state (RUNNING/SLEEPING/COMPLETING) is normalized to
    IDLE because no live run thread exists to own it (boot-restore or job-interruption
    restore). Default ``False`` preserves the plan §6 "Never blanket" contract for true
    runtime stack swaps, where the captured RUNNING is still live.
    """
    # Phase 1 — the ONLY mutation gate (HARD CONSTRAINT 1). Zero mutation off-path.
    if not settings.ENABLE_STACK_SWAP:
        logger.debug('[FLEET_RESTORE] ENABLE_STACK_SWAP off — no-op')
        return

    ps = envelope.pool_state

    # Phase 2 — validation BEFORE any pool mutation (M2 all-or-nothing).
    validate_envelope_integrity(envelope)                       # raises SnapshotIntegrityError
    collisions = set(pool.instances) & set(envelope.instances)  # plain dict read; GIL-safe
    if collisions:
        raise SnapshotIntegrityError(
            f'live instances collide with snapshot: {sorted(collisions)}'
        )

    # Phase 3 — instantiate fresh AgentInstance objects (no thread/slot touched).
    now_wall = time.time()
    now_mono = time.monotonic()
    from agent_cascade.agent_instance import AgentState

    for name, snap in envelope.instances.items():
        inst = _instantiate_instance(snap, pool, now_wall, now_mono)
        inst.is_root = _restore_is_root(envelope.root_instance, name, inst)
        with pool._pool_lock:
            pool.instances[name] = inst
            _known = getattr(pool, '_known_instance_names', None)
            if _known is not None:
                _known.add(name)
            pool._instances_version += 1

    # Phase 4 — pool topology. NO lock nesting: three separate single-lock passes,
    # mirroring the authoritative writers (_update_child_relationship / lifecycle),
    # since children + per-instance child lists are NOT both guarded by _children_lock.
    with pool._children_lock:
        for parent, kids in ps.children.items():
            existing = pool.children.setdefault(parent, [])
            existing.extend(k for k in kids if k not in existing)
    for parent, kids in ps.children.items():
        inst = pool.instances.get(parent)
        if inst is not None:
            with inst._state_lock:
                inst._child_instances = list(kids)
    terminated_set = set(ps.terminated_instances)            # set-like fields are lists
    with pool._pool_lock:
        pool.instance_summaries.update(ps.instance_summaries)
        pool._halted_instances.update(ps.halted_instances)
        pool._compression_halted.update(ps.compression_halted)
        pool.terminated_instances.update(ps.terminated_instances)   # merge, NOT replace

    # Phase 5a — log re-attach (per instance, OUTSIDE all pool locks — this does file I/O).
    for name, snap in envelope.instances.items():
        inst = pool.instances[name]
        pool._reattach_instance_log(inst, snap.log, mcp_block=snap.mcp,
                                    snapshot_id=envelope.snapshot_id)
        # Re-apply after rebuild_conversation (5a) zeroed it (agent_instance.py:756).
        inst._last_actual_token_count = snap.token_counters['last_actual_token_count']

    # Phase 5f — close dangling tool calls left by a hard-killed session (data-level; runs
    # right after 5a rebuilt the conversation, before the state/graph phases). A SIGKILL can
    # interrupt the engine mid-tool before its orphan handler runs, so the on-disk log ends in
    # an assistant function_call with no matching FUNCTION result; a restored conversation
    # carrying that orphan 400s on the next LLM call. Reuses the park path's
    # _inject_killed_tool_result as the single source of truth: it pairs by function_id,
    # appends the standard killed close under _compression_lock, and mirrors the close to the
    # on-disk JSONL. No-op when every trailing call is already answered (the park path already
    # closed it and 5a replayed that close into the rebuilt conversation).
    # Blocked parents in ps.blocking_calls intentionally keep their open call_agent call
    # across park/restore so the delegation chain can resume bottom-up without severing it.
    blocked_parents = {edge['parent'] for edge in ps.blocking_calls if isinstance(edge, dict) and 'parent' in edge}
    for name, snap in envelope.instances.items():
        inst = pool.instances[name]
        # Freeze-the-stack poison skip (BUG_0483 §9.2): a member whose ledger carries an
        # OPEN re-dispatchable tool call must NOT be closed with the killed-result here —
        # the re-drive driver re-dispatches the open call against its REAL result, and a
        # killed close on the same function_id would poison it (the conversation dedup
        # scan in _redispatch_pending_tool would then read the fake close as the answer).
        if (settings.park_exact_preservation_active()
                and any(isinstance(op, dict) and op.get('kind') == 'async_tool'
                        for op in (snap.pending_op_ledger or []))):
            continue
        _inject_killed_tool_result(pool, inst, name, skip_call_agent=(name in blocked_parents))

    # Phase 5b — resume classification (data-level; state writes under each instance lock).
    for name, snap in envelope.instances.items():
        inst = pool.instances[name]
        captured = snap.state['state']
        with inst._state_lock:
            if name in terminated_set or snap.state['is_terminated']:
                inst.state = AgentState.TERMINATED
                inst.is_terminated = True
            elif captured == 'COMPLETING':
                inst.state = AgentState.RUNNING              # transient cleanup state; do not strand
                logger.info('[FLEET_RESTORE] %s COMPLETING -> RUNNING (no cleanup thread)', name)
            # else: captured IDLE stays IDLE; captured RUNNING/SLEEPING kept verbatim
            # (never blanket to IDLE/RUNNING — plan §6 "Never blanket").

    # BUG_0483 (§9.1) freeze-the-stack landing: a REISSUE member lands SLEEPING (the
    # frozen, non-in-flight state) rather than its captured RUNNING/SLEEPING, so the
    # re-drive driver owns the single wake transition and a later park never grace-waits
    # on it as an "in-flight" turn. Keyed on the DURABLE captured park_state (envelope
    # is in scope here); terminated members are left untouched.
    if settings.park_exact_preservation_active():
        for name, snap in envelope.instances.items():
            inst = pool.instances[name]
            if snap.park_state != ParkState.REISSUE.value or inst.is_terminated:
                continue
            with inst._state_lock:
                inst.state = AgentState.SLEEPING
            logger.info('[FLEET_RESTORE] %s reissue member -> SLEEPING (driver-owned wake)',
                        name)

    # Phase 5c — re-seed the call graph from captured ORDERING only (m2). active_stack is
    # a concrete List[tuple] guarded by _execution._state_lock (parallel_manager.py:24-27),
    # so an in-place slice re-seed under that lock is the only (non-nested) path.
    stack = pool._execution.active_stack
    restored_order = [(e[0], e[1]) for e in ps.active_stack if e[0] in pool.instances]
    missing = [e[0] for e in ps.active_stack if e[0] not in pool.instances]
    if missing:
        logger.warning('[FLEET_RESTORE] stack entries absent from snapshot, dropped: %s', missing)
    with pool._execution._state_lock:
        stack[:] = restored_order

    # Phase 5d — re-block parents from captured parent->child waiting edges. Edges are used
    # for STATE SELECTION + validation only, never as a runtime container (no live blocking_calls
    # field on the pool; adding one = dead code).
    index = {name: i for i, (name, _d) in enumerate(restored_order)}
    for edge in ps.blocking_calls:
        parent, child = edge['parent'], edge['child']
        if parent not in index or child not in index:
            logger.warning('[FLEET_RESTORE] blocking edge references non-restored name, skipped: %r', edge)
            continue
        if index[parent] >= index[child]:
            logger.warning('[FLEET_RESTORE] blocking edge order inconsistent with stack, skipped: %r', edge)
            continue
        inst = pool.instances[parent]
        with inst._state_lock:
            inst.state = AgentState.RUNNING                 # a blocked parent was RUNNING live

    # Phase 5e — job/boot-restore state normalization (opt-in; default OFF). A restore
    # whose run threads are gone (park force-halted every in-flight turn) leaves captured
    # RUNNING/SLEEPING stale, and Phase 5d just re-blocked any parent back to RUNNING.
    # Normalizing HERE (after 5d) is what makes the root accept the next turn; doing it in
    # 5b would be undone by 5d for any instance that was a blocked parent.
    # BLOCKED PARENTS of a parked in-flight call_agent chain (the `blocked_parents` set
    # computed earlier in Phase 5f, ~L1376) are EXCLUDED: they sit patiently on their
    # still-open call_agent and are restored RUNNING intact; the chain resolves naturally
    # once the leaf is re-kicked, so the ancestors must NOT be collapsed to IDLE here
    # (that would trash a waiting session). Freeze-the-stack resume members join the skip
    # set: their SLEEPING landing (5b2) is the frozen state the re-drive driver owns, so
    # collapsing them to IDLE here would erase the wake point before the driver runs.
    if normalize_states:
        skip_names = set(blocked_parents)
        freeze_names = _freeze_resume_names(pool)
        if freeze_names:
            skip_names |= freeze_names
        _normalize_restored_run_states(pool, reason='job-restore', skip_names=skip_names or None)

    # Phase 6 — KV verify/arm per streaming instance (verify+arm only; plan §5).
    from agent_cascade import state_ops
    for name, snap in envelope.instances.items():
        if snap.kv is None:
            continue
        inst = pool.instances[name]
        if inst.is_terminated:
            continue
        if not state_ops.verify_and_restore_instance_kv(pool, inst, snap.kv):
            logger.info(
                '[FLEET_RESTORE] %s — KV not restorable, falling back to message-only cold start', name)

    # Warm-reset — after KV arm (so prefix cache is preserved) and after state normalization,
    # put restored warm-reuse system agents back into the clean reusable shape so the warm
    # reuse gates pass. Runs before Phase 7 message re-enqueue.
    _reset_restored_warm_system_agents(pool)

    # Phase 7 — message re-enqueue (self-locking, OUTSIDE pool locks). Per-instance FIFO
    # order is preserved by enqueue; terminated/dead names drop their queued messages.
    for name, texts in ps.message_queues.items():
        if name in pool.terminated_instances or name not in pool.instances:
            logger.debug('[FLEET_RESTORE] dropping queued messages for dead instance %s', name)
            continue
        for text in texts:
            pool.enqueue_message(name, text)                # self-locks _queue_lock; non-blocking


# ── Park / Activate swap primitive & stack registry (S4) ─────────────────────
#
# A "stack" is one parked-or-active fleet (the set of instances reachable from one
# root). At most one stack is active in the pool at a time; parked stacks live on
# disk as snapshot envelopes. The swap primitive parks the active stack (bounded
# grace window per in-flight turn, then force-halt + discard on expiry, then real
# async teardown) and activates a parked one — atomically, with rollback so the
# pool is never left empty. All behaviour is gated behind ``settings.ENABLE_STACK_SWAP``.

#: Standard killed-tool-result text injected when a wedged in-flight turn is force-
#: halted. Matches ``tool_execution._handle_orphaned_tool_calls`` verbatim so a
#: discarded turn and a normally-halted turn carry the same coherent tool result;
#: the async-shell/CLI heartbeat variant of this result is emitted by the trackers'
#: ``kill_all`` themselves, not duplicated here.
KILLED_TOOL_RESULT_TEXT = 'Tool execution skipped: instance {inst_name} was halted/stopped'

#: Standard marker text substituted for the result of an in-flight or not-yet-run
#: tool when the user presses the Terminate-tool button. Distinct from
#: ``KILLED_TOOL_RESULT_TEXT``: terminate does NOT halt the run — the turn
#: completes normally with these markers and the agent stays RUNNING, so the
#: wording names an explicit user abort rather than a halt/stop. Emitted by
#: ``tool_execution`` for both the not-yet-dispatched tools (loop head) and the
#: currently-blocking tool (post-dispatch overwrite); the foreground OS-tree kill
#: unblocks the blocking call, but a kill failure never breaks this marker path.
TOOL_TERMINATED_TEXT = '[TOOL TERMINATED] execution aborted by user request (instance {inst_name})'

#: Sibling of ``TOOL_TERMINATED_TEXT`` substituted when the user aborts a tool batch with
#: DETACH instead of Stop: the in-flight processes are deliberately left running, so the
#: marker names the still-live PIDs (from the pool's detach record, never re-derived) and
#: says so. ``pid_list`` is the human-readable comma list, or ``'unknown'`` when no PID is
#: recorded (pure sync blocking-I/O tools expose no handle) — never fabricated. Same
#: two-field/one-constant/both-sites contract as ``TOOL_TERMINATED_TEXT``.
TOOL_DETACHED_TEXT = ('[TOOL DETACHED] execution left running at user request (instance {inst_name}); '
                      'process still running, pid {pid_list}')


def _sessions_dir(pool) -> Path:
    """The pool's root-session-file dir (``<log_dir>/sessions``)."""
    from agent_cascade.instance_id import get_session_log_dir
    from agent_cascade.session_file import session_files_dir_for_log_dir
    return session_files_dir_for_log_dir(get_session_log_dir(pool))


def _iter_root_session_files(pool) -> Iterator[Tuple[Path, 'SessionFile']]:
    """Yield ``(path, SessionFile)`` for every ROOT session file in the pool's sessions dir.

    Delegates to the shared root-only scan
    (:func:`agent_cascade.session_file.iter_root_session_files`) — subagent manifests are
    skipped, unreadable files fail-soft, sorted filename order.
    """
    from agent_cascade.session_file import iter_root_session_files
    yield from iter_root_session_files(_sessions_dir(pool))


def _stack_state_recency(sf: 'SessionFile') -> Tuple[float, str]:
    """Sort key for a manifest's embedded ``stack_state``: the newest capture wins.

    ``created_at`` is the capture's wall-clock stamp; a legacy/hand-edited state without
    a numeric one sorts oldest (``0.0``). ``last_update`` breaks ties so two captures in
    the same clock tick still order deterministically.
    """
    state = sf.stack_state if isinstance(sf.stack_state, dict) else {}
    created = state.get('created_at')
    try:
        created_num = float(created)
    except (TypeError, ValueError):
        created_num = 0.0
    return created_num, sf.last_update or ''


def _find_root_session_for_stack(pool, stack_id: str) -> Tuple[Optional[Path], Optional['SessionFile']]:
    """Resolve ``(path, SessionFile)`` for ``stack_id``; ``(None, None)`` when unknown.

    Join order: a manifest whose embedded ``stack_state`` names the stack wins outright —
    and among those the NEWEST capture (``stack_state.created_at``) wins, because a root
    log rotates and leaves older manifests holding stale captures whose logs retention
    may already have removed (BUG_0539). Returning the first sorted-filename match would
    pick the oldest manifest and shadow the live capture, so boot would refuse the stale
    state and lose the idle fleet to legacy replay. Only when no manifest embeds the
    stack does a manifest whose ``instance_name`` matches (a freshly registered root that
    has not parked yet) apply; among those the one already carrying a ``stack_state``
    wins, then the newest ``created_at``. Read-only.
    """
    best_embedded: Optional[Tuple[Tuple[float, str], Path, Any]] = None
    best: Optional[Tuple[bool, str, Path, Any]] = None
    for path, sf in _iter_root_session_files(pool):
        if (sf.stack_state or {}).get('stack_id') == stack_id:
            key = _stack_state_recency(sf)
            if best_embedded is None or key > best_embedded[0]:
                best_embedded = (key, path, sf)
            continue
        if sf.instance_name == stack_id:
            cand = (bool(sf.stack_state), sf.created_at or '', path, sf)
            if best is None or cand[:2] > best[:2]:
                best = cand
    if best_embedded is not None:
        return best_embedded[1], best_embedded[2]
    if best is None:
        return None, None
    return best[2], best[3]


def _envelope_from_stack_state(raw: Any, *, source: str = 'stack_state') -> SnapshotEnvelope:
    """Reconstruct an envelope from an embedded ``stack_state`` dict (fail-closed).

    Same validation chain as the legacy disk loader (``migrate_envelope`` version
    window, then ``SnapshotEnvelope.from_dict``), with structural failures wrapped
    as ``ValueError``.
    """
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f'{source} is empty or not a dict')
    try:
        raw = migrate_envelope(dict(raw))
        return SnapshotEnvelope.from_dict(raw)
    except (KeyError, TypeError) as exc:
        raise ValueError(f'{source} does not match the snapshot schema: {exc}') from exc


def _manifest_stack_state(payload: dict) -> dict:
    """BUG_0567 B.1: drop ``compression_summary`` from the *manifest-embedded* snapshot only.

    The cumulative summary text already lives in the conversation as the
    ``--- CONTEXT COMPRESSED`` marker, so persisting it inside every ``stack_state``
    is pure redundancy. We strip it ONLY here, at the manifest-embed boundary — never
    at ``_capture_instance`` — so the in-memory envelope, the in-process park/activate
    swap, and the ``_CAPTURED_SCHEMA`` pins all stay intact.

    COPY BEFORE POPPING (bug trap): ``InstanceSnapshot.to_dict`` returns nested block
    dicts SHARED BY REFERENCE with the live ``InstanceSnapshot`` the caller retains for
    an in-process rollback. An in-place pop on the ``to_dict()`` output would corrupt
    that envelope and silently strip the summary from the swap path. So the payload,
    the ``instances`` map, each snapshot dict, and each ``compression`` dict are copied
    before the pop; the caller's payload is left untouched.
    """
    out = dict(payload)
    instances = out.get('instances')
    if isinstance(instances, dict):
        scrubbed = {}
        for name, snap in instances.items():
            if isinstance(snap, dict) and isinstance(snap.get('compression'), dict):
                snap = dict(snap)                                   # don't mutate the live snapshot dict
                snap['compression'] = dict(snap['compression'])     # don't mutate the shared compression block
                snap['compression'].pop('compression_summary', None)
            scrubbed[name] = snap
        out['instances'] = scrubbed
    return out


def _write_stack_state(pool, envelope: SnapshotEnvelope, *,
                       only_if_current: bool = False) -> bool:
    """Embed ``envelope`` as the root session file's ``stack_state`` (BUG_0478 Phase 2).

    Resolves the stack's root session file through the live pool's logger registry, so a
    park/snapshot always lands on the manifest of the stack it captured. Best-effort:
    returns False (with a warning) when no manifest can be resolved — the in-memory
    envelope the caller holds stays valid for an in-process rollback either way.

    ``only_if_current``: skip the write when the manifest already
    holds a NEWER capture of the same stack — the resume driver's post-drive
    write-back must not clobber a park that completed mid-drive. Checked under the
    A7 dir lock, so compare-and-write is atomic.
    """
    from datetime import datetime

    from agent_cascade.session_file import (SCHEMA_VERSION, locked_session_rmw,
                                            resolve_session_file, write_session_file)

    log_path = _resolve_instance_log_path(pool, envelope.stack_id)
    if not log_path:
        roots = [n for n, i in getattr(pool, 'instances', {}).items()
                 if not _safe_get(i, 'parent_instance')]
        log_path = _resolve_instance_log_path(pool, roots[0]) if roots else None
    if not log_path:
        logger.warning('[STACK_SWAP] cannot resolve a session log for stack %r; '
                       'stack_state not persisted', envelope.stack_id)
        return False

    # BUG_0483 A7 (§9.5): resolve -> mutate -> write is ONE locked RMW on the pool's
    # sessions dir, so a concurrent manifest writer cannot drop this stack_state
    # (lost update) and this write cannot drop theirs.
    def _rmw() -> Optional[bool]:
        sf = resolve_session_file(log_path)
        if sf is None:
            return None
        if only_if_current:
            # Currency guard: never clobber a NEWER capture of
            # the same stack persisted while this caller's envelope was in flight.
            persisted = getattr(sf, 'stack_state', None)
            if (isinstance(persisted, dict)
                    and persisted.get('stack_id') == envelope.stack_id
                    and isinstance(persisted.get('created_at'), (int, float))
                    and persisted['created_at'] > envelope.created_at):
                logger.info('[STACK_SWAP] stale write-back skipped — stack %r '
                            'superseded by a newer capture', envelope.stack_id)
                return False
        try:
            # BUG_0567 B.2: strip compression_summary from the manifest copy only; the
            # envelope the caller retains (in-process rollback / swap) keeps it intact.
            sf.stack_state = _manifest_stack_state(envelope.to_dict())
            sf.schema_version = SCHEMA_VERSION
            sf.last_update = datetime.now().isoformat()
            write_session_file(sf, _sessions_dir(pool))
        except OSError as exc:
            logger.warning('[STACK_SWAP] failed to persist stack_state for %r: %s',
                           envelope.stack_id, exc)
            return False
        return True

    outcome = locked_session_rmw(_sessions_dir(pool), _rmw)
    if outcome is None:
        logger.warning('[STACK_SWAP] no session manifest for stack %r (log %s); '
                       'stack_state not persisted', envelope.stack_id, log_path)
        return False
    return outcome


def _persist_active_stack(stack_id: Optional[str]) -> None:
    from agent_cascade.session_state_store import save_active_stack_id
    save_active_stack_id(stack_id)


# ── BUG_0483 A1 (§9.4): swap-in-progress barrier ─────────────────────────────

_SWAP_GUARD_REGISTRY_LOCK = threading.Lock()


def _swap_guard_lock(pool):
    """The per-pool park/swap guard RLock, created lazily (double-checked)."""
    guard = getattr(pool, '_swap_guard', None)
    if guard is None:
        with _SWAP_GUARD_REGISTRY_LOCK:
            guard = getattr(pool, '_swap_guard', None)
            if guard is None:
                guard = threading.RLock()
                pool._swap_guard = guard
    return guard


@contextmanager
def _swap_guarded(pool):
    """Serialize the park/swap barrier per pool — edge 1 (double-swap latch).

    Two concurrent parks interleaved: both latched, both force-halted, both captured
    (the second seeing a half-cleared pool), both cleared — corrupting the envelope
    and the pool state. The barrier makes the second caller an idempotent no-op: a
    different thread that finds it held short-circuits without touching the pool;
    same-thread re-entry (``swap_stack`` -> ``park_active_stack``) proceeds, and the
    depth counter keeps ``_swap_in_progress`` set until the OUTERMOST frame exits.

    Yields ``True`` when this frame owns the barrier, ``False`` when it
    short-circuited. The run-loop swap gate (``engine/run_loop.py``) reads
    ``pool._swap_in_progress`` so a turn that starts inside the capture window winds
    down at its next boundary instead of racing the pool clear.
    """
    guard = _swap_guard_lock(pool)
    if not guard.acquire(blocking=False):
        logger.debug('[STACK_SWAP] swap barrier held by another thread — no-op '
                     '(BUG_0483 A1)')
        yield False
        return
    depth = getattr(pool, '_swap_guard_depth', 0)
    pool._swap_guard_depth = depth + 1
    pool._swap_in_progress = True
    try:
        yield True
    finally:
        pool._swap_guard_depth = depth
        if depth == 0:
            pool._swap_in_progress = False
        guard.release()


def register_active_stack(stack_id: str) -> None:
    """Point the persisted active-stack pointer (``config/session_state.json``) at
    ``stack_id``. Public entry point for the boot / job / new-session / load-session
    paths.
    """
    _persist_active_stack(stack_id)


def attach_active_stack_telemetry(pool, stack_id: str) -> None:
    """Re-point the pool's process-singleton TelemetryCollector at ``stack_id``.

    Companion to ``register_active_stack``, which is telemetry-blind by design. The
    collector keys itself once at construction (``__init__``) and only ever re-keys
    through ``attach_session`` — which production code historically called from
    ``activate_stack`` alone. Every runtime path that mints/foregrounds a fresh stack
    via ``register_active_stack`` WITHOUT going through ``activate_stack`` (New Session,
    import/load-session, headless job) therefore left the running collector bound to the
    PREVIOUS stack, bleeding the new stack's turns into the old stack's keyed file and
    aggregates until the next restart (BUG_0388).

    Mirrors the re-key hook inside ``activate_stack``; that function is deliberately
    left untouched so boot / swap-rollback keep their single, tested hook. Idempotent,
    and a no-op when swap is disabled, the pool has no collector, or the id is unsafe
    (``attach_session`` validates). Never raises into the caller — a telemetry fault
    must not strand an already-successful session switch.
    """
    telem = getattr(pool, 'telemetry', None)
    if telem is not None and settings.ENABLE_STACK_SWAP and hasattr(telem, 'attach_session'):
        try:
            telem.attach_session(stack_id)
        except Exception:
            logger.exception('[STACK_SWAP] telemetry attach_session(%s) failed', stack_id)


def load_boot_stack(pool) -> Optional[SnapshotEnvelope]:
    """Envelope to activate at boot, or None to use the legacy log loader.

    Reads the persisted active stack id's embedded ``stack_state`` from its ROOT
    session file (BUG_0478). Anything that would make the restore unsafe (missing
    state, unreadable envelope, missing/diverged log) returns None — fail-open to the
    legacy path and never touch the pool first.
    """
    from agent_cascade.session_state_store import load_active_stack_id
    target = load_active_stack_id()
    if not target:
        return None
    _path, sf = _find_root_session_for_stack(pool, target)
    if sf is None or not sf.stack_state:
        return None
    try:
        env = _envelope_from_stack_state(sf.stack_state)
        if repair_snapshot(env) is None:        # corrupt identity/log -> non-repairable
            logger.warning('[STACK_SWAP] boot snapshot not repairable - legacy load')
            return None
        validate_envelope_integrity(env)         # missing/truncated/diverged log -> legacy
    except (ValueError, OSError, SnapshotIntegrityError) as exc:
        logger.warning('[STACK_SWAP] boot snapshot unusable (%s) - legacy load', exc)
        return None
    return env


def _swap_latch(pool) -> Optional[threading.Event]:
    """Return (and lazily create) the per-pool turn-boundary swap latch.

    The real pool mints ``_pending_swap_event`` in ``__init__`` under the feature
    flag; this self-heals it for pools built while the flag was off (e.g. a test
    that flips the flag later), so park always has a latch to set and run_loop,
    which reads it with a ``getattr`` default, can observe it.
    """
    ev = getattr(pool, '_pending_swap_event', None)
    if ev is None:
        ev = threading.Event()
        pool._pending_swap_event = ev
    return ev


def _single_active_child_chain(instances: Dict[str, Any], root_id: str) -> List[str]:
    """Walk the single-active-child descent from ``root_id`` to the deepest non-terminated
    descendant; return the chain ``[root_id, ..., leaf]``.

    Single source of truth for leaf selection, shared by the pre-park leaf-resume gate
    (:func:`agent_cascade.job_driver._main_chain_gate`) and the park force-halt loop
    (:func:`park_active_stack`), so both pick the SAME leaf. Parallel sibling branches are
    unsupported (the first non-terminated child wins, the common nested-``call_agent``
    case); ``seen`` bounds the walk against a malformed parent cycle. Works for any
    single-active-child depth.
    """
    children: Dict[str, List[str]] = {}
    for name, inst in instances.items():
        parent = getattr(inst, 'parent_instance', None)
        if parent:
            children.setdefault(parent, []).append(name)
    chain, cur, seen = [root_id], root_id, set()
    while cur in children and cur not in seen:
        seen.add(cur)
        kids = [c for c in children[cur]
                if not getattr(instances.get(c), 'is_terminated', False)]
        if not kids:
            break
        cur = kids[0]  # single-active-child nested-call shape; parallel sibling branches unsupported
        chain.append(cur)
    return chain


def _inflight_turn_instances(pool) -> List[Any]:
    """Instances whose run loop is mid-turn (the turns a grace window protects).

    In-flight == state ``RUNNING`` and not terminated: that is exactly the window
    during which the engine is in an LLM call or tool batch, i.e. the point a
    force-halt could corrupt. ``IDLE`` instances are already at a turn boundary;
    ``SLEEPING`` instances are parked on async results (drained, not interrupted)
    and ``TERMINATED`` are gone. State reads are GIL-atomic single reads — a read-
    only writer needs no lock.
    """
    out: List[Any] = []
    for name, inst in list(dict(getattr(pool, 'instances', {})).items()):
        if name in getattr(pool, 'terminated_instances', set()):
            continue
        state = getattr(inst, 'state', None)
        if state is not None and getattr(state, 'name', None) == 'RUNNING':
            out.append(inst)
    return out


def _kill_instance_tools(pool, name: str) -> None:
    """Kill a single instance's in-flight background tools via the REAL trackers.

    Delegates to the shared ``kill_instance_tools`` helper (best-effort per
    tracker so one tracker's absence or failure never aborts the park).
    """
    from agent_cascade.async_shell_pkg.kill import kill_instance_tools
    kill_instance_tools(pool, name)


def _drain_async_tasks(pool, names: List[str]) -> None:
    """Terminate every instance's background tools, then shut down the async executor.

    M4: ``AsyncShellTracker.kill_all`` for shell and CLI tasks per instance, then a
    single non-blocking ``_async_registry.shutdown(wait=False)``. ``kill_all`` is
    idempotent (already-killed tasks return 0), so it is safe to run this fleet-wide
    even after a force-halt already killed a wedged instance's tools. Tracker
    lookups are guarded so a double without trackers simply no-ops.
    """
    for name in names:
        _kill_instance_tools(pool, name)
    registry = getattr(pool, '_async_registry', None)
    if registry is not None and hasattr(registry, 'shutdown'):
        try:
            registry.shutdown(wait=False)
        except Exception as e:  # noqa: BLE001 — executor shutdown is non-critical to the park
            logger.debug('[STACK_SWAP] async registry shutdown failed (non-critical): %s', e)


def _msg_get(msg, key, default=None):
    """Read ``key`` off a Message that is either an attr-style model or a dict."""
    if isinstance(msg, dict):
        return msg.get(key, default)
    return getattr(msg, key, default)


def _inject_killed_tool_result(pool, inst, name: str, *, skip_call_agent: bool = False) -> None:
    """Close a force-halted turn's dangling tool calls with the standard killed result.

    Called from both the park path (``_force_halt_turn``: a force-halted wedged turn) and the
    boot/restore path (``restore_fleet_snapshot`` Phase 5f: a log left dangling by a SIGKILL
    mid-tool). Either way it is a no-op when every trailing call is already answered.

    Mirrors ``tool_execution._handle_orphaned_tool_calls`` in SHAPE: for every assistant
    ``function_call`` (this codebase uses the legacy single-call model — the id lives in
    ``extra.function_id``) in the ACTIVE TAIL (after the last compression marker) that has
    NO matching FUNCTION result yet, append one
    ``Message(role=FUNCTION, name=call.name, content=<standard text>,
    extra={'function_id': <call id>, 'tool_success': False})``. Pairing by ``function_id``
    is what keeps the half-discarded turn free of orphaned call ids on the next restored
    LLM call. If the turn has no unpaired call, nothing is appended — a lone FUNCTION
    result with no matching call is itself an invalid shape and would 400 on replay.

    Calls BEFORE the last compression marker are subsumed (never sent to the LLM) and are
    deliberately left alone: appending their close at the conversation end puts it far from
    the call, so the LLM working set (which slices the call away) cannot pair it and the
    send-time sanitizer drops it on every request — the phantom re-emitted on each reload
    (BUG_0475). The whole conversation is still scanned for already-answered ids, so a real
    earlier result keeps a same-id call closed.

    This is a best-effort coherence close. On the park path it repairs a turn whose engine
    thread is wedged in a blocking tool and may never reach the live orphan handler; on the
    boot/restore path it repairs a conversation whose on-disk log was cut off mid-tool by a
    hard kill. On PARK the FUNCTION close below is appended under ``inst._compression_lock``
    -- the same lock the engine's ``_handle_orphaned_tool_calls`` serializes on -- but that
    lock only SERIALIZES the two appends against interleaving; it does NOT by itself stop the
    double-close. What discards a tool that unblocks mid-park is the identity halt: the run-loop
    turn-boundary gate (engine/run_loop.py) and the engine-side ``_swap_identity_lost`` guard
    (engine/tool_execution.py) drop the late real result once this instance has been parked out
    of ``pool.instances``, so exactly one FUNCTION result -- this killed close -- stands per
    function_id. On the boot/restore path no run thread exists for the freshly-rebuilt
    instance, so the lock is uncontended and the ``answered_ids`` scan alone guarantees one
    close per function_id.
    Best-effort throughout: a double without a list ``conversation`` is skipped silently.
    """
    from agent_cascade.llm.schema import FUNCTION, Message


    text = KILLED_TOOL_RESULT_TEXT.format(inst_name=name)
    conversation = getattr(inst, 'conversation', None)
    if conversation is None or not hasattr(conversation, 'append') or not hasattr(conversation, '__iter__'):
        return
    # Serialize against the engine's orphan handler (engine/tool_execution.
    # _handle_orphaned_tool_calls), which appends FUNCTION results under this same lock.
    # The lock keeps the answered_ids scan + append below atomic vs the orphan handler so
    # the scan is not torn mid-park. It does NOT prevent the late double close -- that is
    # the engine-side _swap_identity_lost guard, which drops the wedged tool's real result
    # once this instance is parked out of pool.instances. Doubles without a lock (capture
    # tests) fall through to nullcontext and behave as before.
    lock = getattr(inst, '_compression_lock', None)

    injected = []
    try:
        with (lock if lock is not None else nullcontext()):
            msgs = list(conversation)
            # Sentinel for an id-less trailing call's synthetic close. Lazy import avoids
            # an agents<->snapshot load-time cycle; resolved at call time. See BUG_0415.
            from agent_cascade.agents.message_sanitize import ORPHAN_TOOL_CALL_ID

            # Collect ids/names already answered by a FUNCTION result. This scan spans the
            # WHOLE conversation (an earlier real result still counts as the answer).
            answered_ids, answered_names = set(), set()
            for m in msgs:
                if _msg_get(m, 'role') == FUNCTION:
                    fc_extra = _msg_get(m, 'extra') or {}
                    if fc_extra.get('function_id'):
                        answered_ids.add(fc_extra['function_id'])
                    if _msg_get(m, 'name'):
                        answered_names.add(_msg_get(m, 'name'))

            # Only the ACTIVE TAIL (messages after the last compression marker) is sent to
            # the LLM; everything before it is subsumed by the summary. A dangling call from
            # that subsumed region needs no close and MUST NOT get one: appending its close at
            # the conversation end (far from the call) produced a stray FUNCTION result the
            # LLM working set could not pair (the call is sliced away), so the send-time
            # sanitizer dropped it on every call while the UI kept rendering it — the
            # "Tool execution skipped" phantom (BUG_0475). No markers -> full history is the
            # tail, so every call is in scope (unchanged behaviour).
            from agent_cascade.prompts.dna import COMPRESSION_MARKER
            last_marker_idx = -1
            for i, m in enumerate(msgs):
                content = _msg_get(m, 'content')
                if (_msg_get(m, 'role') == 'user' and isinstance(content, str)
                        and content.startswith(COMPRESSION_MARKER)):
                    last_marker_idx = i

            # Close every tail assistant function_call that has no matching result.
            for i, m in enumerate(msgs):
                if i <= last_marker_idx:
                    continue
                if _msg_get(m, 'role') != 'assistant':
                    continue
                fc = _msg_get(m, 'function_call')
                if fc is None:
                    continue
                call_name = _msg_get(fc, 'name') or _msg_get(m, 'name')
                # A call_agent is a tracked delegation that either already has a real result
                # or will get one when the child completes; a killed-placeholder for it is
                # never correct (a duplicate FUNCTION result -> 400). Skip it unconditionally
                # (supersedes the skip_call_agent flag, which only covered the park path).
                if call_name == 'call_agent':
                    continue
                raw_id = (_msg_get(m, 'extra') or {}).get('function_id')
                if raw_id:
                    # id-present: the engine stamps function_id on every FUNCTION result (real
                    # id or the ORPHAN sentinel), so id-pairing is complete. A name match to an
                    # EARLIER answered call of the same name must NOT suppress this still-open
                    # trailing call — that is the dominant SIGKILL-mid-tool case (a tool the
                    # agent used earlier in the conversation).
                    if raw_id in answered_ids:
                        continue
                else:
                    # id-less: best-effort name fallback; the synthetic close carries the ORPHAN sentinel.
                    raw_id = ORPHAN_TOOL_CALL_ID
                    if call_name and call_name in answered_names:
                        continue
                fn_msg = Message(
                    role=FUNCTION, name=call_name or 'stack_swap', content=text,
                    extra={'function_id': raw_id, 'tool_success': False},
                )
                conversation.append(fn_msg)
                injected.append(fn_msg)
                answered_ids.add(raw_id)
                if call_name:
                    answered_names.add(call_name)
    except Exception as e:  # noqa: BLE001 — schema build must never abort the park
        logger.debug('[STACK_OPS] could not inject killed-tool result for %s: %s', name, e)

    # Mirror the injected closes to the on-disk JSONL so the restored log is coherent.
    # Mirrors only what THIS call appended (``injected``), kept OUTSIDE the compression
    # lock so disk IO never holds it; best-effort, never raises.
    #
    # NO per-message ``metadata`` key: a record carrying ``metadata`` is the JSONL's
    # header-line shape, so every reader (``_parse_json_line``, the logger's history
    # loaders and marker sync/consolidation) treated the close as metadata and skipped it.
    # The close was then invisible on the next restore -> the same call looked unanswered
    # -> a fresh placeholder was re-injected on every reload (BUG_0475). Keep the record a
    # plain FUNCTION message so it round-trips like any real tool result.
    loggers = getattr(pool, 'instance_loggers', None)
    try:
        logger_obj = loggers.get(name) if (loggers is not None and hasattr(loggers, 'get')) else None
        if logger_obj is not None and hasattr(logger_obj, 'log_message'):
            for m in injected:
                logger_obj.log_message({
                    'role': FUNCTION, 'name': _msg_get(m, 'name'),
                    'content': _msg_get(m, 'content'),
                    'extra': _msg_get(m, 'extra'),
                })
    except Exception as e:  # noqa: BLE001 — logging the discarded turn is non-critical
        logger.debug('[STACK_OPS] could not log killed-tool result for %s: %s', name, e)


def _stamp_pre_park_state(inst, name: str) -> None:
    """Record the pre-park state BEFORE any IDLE transition (BUG_0483 §10).

    The ONE durable "was live at the barrier" trace: the capture's park_state
    derivation, ``_blocking_edges``' second pass, and run_child_core's harvest guard
    all key on it. ENABLE_STACK_SWAP-gated (not the freeze gate) because it feeds
    LIVE-instance predicates; the envelope's state-block read of the stamp stays
    freeze-gated in ``_capture_instance`` (flag-off byte-identity). The stamp must
    never abort the park."""
    if settings.ENABLE_STACK_SWAP:
        try:
            inst._park_state_before = inst.state
        except Exception:  # noqa: BLE001 — the stamp must never abort the park
            logger.debug('[STACK_SWAP] could not stamp pre-park state for %s', name, exc_info=True)


def _freeze_resume_names(pool) -> Optional[set]:
    """Pool instance names whose mirrored carrier marks them REISSUE members.

    Keys on the DURABLE ``_park_state`` carrier mirrored onto the instance at restore
    (never live state), so it works for normalization passes that run AFTER the envelope
    is gone (boot-restore). Dual-gated: ``None`` when the freeze gate is off or no
    member is a REISSUE member — callers treat ``None`` as "nothing to skip"."""
    if not settings.park_exact_preservation_active():
        return None
    return {n for n, i in pool.instances.items()
            if getattr(i, '_park_state', None) == ParkState.REISSUE.value} or None


def _transition_instance_to_idle(inst, name: str, what: str) -> None:
    """Best-effort transition of ``inst`` to IDLE; log a warning on failure.

    Shared by ``_force_halt_turn`` (wedged turn) and ``_suspend_turn`` (suspended
    leaf).  The state transition must never block the park — a last-resort direct
    set is attempted inside the outer ``except``.
    """
    try:
        from agent_cascade.agent_instance import AgentState
        transition = getattr(inst, '_transition', None)
        if callable(transition):
            transition(AgentState.IDLE)
        else:
            inst.state = AgentState.IDLE
    except Exception as e:  # noqa: BLE001 — state transition must not block the park
        logger.warning('[STACK_SWAP] could not transition %s %s to IDLE: %s', what, name, e)
        try:
            from agent_cascade.agent_instance import AgentState
            inst.state = AgentState.IDLE
        except Exception:  # noqa: BLE001 — last-resort direct set, park must proceed
            pass


def _force_halt_turn(pool, inst, name: str, *, skip_call_agent: bool = False) -> Optional[str]:
    """Force-halt + discard one wedged in-flight turn at its last coherent point.

    Order is deliberate: kill the instance's background tools FIRST (so nothing still
    writing produces a result for a turn we are discarding), mark the instance halted,
    transition it to ``IDLE`` via the engine's canonical ``_transition`` (the discarded-
    turn boundary — NOT ``TERMINATED``; the instance itself is preserved and rehydrates
    later, and the run-loop identity gate keeps its wedged thread from resuming), then
    inject the paired killed-tool-results to close the partial turn's tool calls.

    Returns ``name`` when THIS call newly added it to ``_halted_instances`` — a
    transient park-forced halt that ``park_active_stack`` must exclude from the
    captured snapshot so it is not propagated into the restored pool (BUG_0377).
    Returns ``None`` when it was ALREADY halted before this call, i.e. a genuine
    pre-existing (manual/compression) halt the snapshot must preserve.
    """
    _stamp_pre_park_state(inst, name)
    _kill_instance_tools(pool, name)
    halted = getattr(pool, '_halted_instances', None)
    was_already_halted = halted is not None and name in halted  # check BEFORE the add
    if halted is not None and hasattr(halted, 'add'):
        halted.add(name)
    _transition_instance_to_idle(inst, name, 'wedged turn')
    _inject_killed_tool_result(pool, inst, name, skip_call_agent=skip_call_agent)
    return None if was_already_halted else name


def _suspend_turn(pool, inst, name: str) -> None:
    """Suspend the LEAF of a parked nested ``call_agent`` chain for resumable re-drive.

    Sibling of :func:`_force_halt_turn` for the working end of the chain (the deepest
    in-flight descendant), where the delegated work is actually happening. Unlike a force-
    halt, this does NOT collapse the interrupted turn: it kills the instance's background
    tools (same M4 teardown, so nothing still-writing can emit a result for a turn we are
    checkpointing), transitions it to ``IDLE`` at the turn boundary (so its wedged run
    thread unwinds at the swap-latch exactly as a force-halt does), but leaves the trailing
    unanswered tool call OPEN so the capture's ledger records it as an ``async_tool`` op
    and the re-drive driver re-dispatches it — completing the turn against its real result
    instead of closing it with a killed-result and re-driving from a poisoned point.

    A park-suspend is transient (the run loop is already stopped at the swap boundary), so
    — mirroring the BUG_0377 ``was_already_halted`` rule — it is NOT added to
    ``_halted_instances`` (which would re-halt the restored instance and reject every new
    turn), while a genuinely pre-existing (manual/compression) halt is left in place.
    Returns ``None`` always: unlike a newly-forced force-halt there is nothing to exclude
    from the captured halted-set.
    """
    _stamp_pre_park_state(inst, name)
    _kill_instance_tools(pool, name)
    halted = getattr(pool, '_halted_instances', None)
    # Do NOT add: a suspend is transient. If it was already halted, that genuine durable
    # halt stays untouched. If it was not, it is not halted — nothing to do.
    was_already_halted = halted is not None and name in halted
    _transition_instance_to_idle(inst, name, 'suspended leaf')
    if was_already_halted:
        logger.debug('[STACK_SWAP] leaf %s suspended but already halted (durable halt preserved)', name)
    return None


def _release_held_slots(pool, instances: Dict[str, Any]) -> None:
    """Release sticky-slot permits held by the instances being parked.

    A parked stack must not keep an autoloader slot resident — otherwise the slot
    stays pinned against a stack that is no longer running. Mirrors the capture-and-
    nullify-release pattern of ``lifecycle._release_slot_on_lifecycle_event``: only
    instances actually holding a permit (``_slot_release`` set) are released, via the
    real ``slot_queue.release_slot_permit`` seam. Fully best-effort and inert when
    the scheduler seam is absent (a bare double, or a pool with no router) so it does
    nothing the pool was not already doing.
    """
    try:
        from agent_cascade.slot_queue import release_slot_permit
    except Exception as e:  # noqa: BLE001 — slot teardown is non-critical to the park
        logger.debug('[STACK_SWAP] slot release unavailable, skipping: %s', e)
        return
    scheduler = getattr(getattr(pool, 'api_router', None), 'scheduler', None)
    pools = getattr(scheduler, '_pools', None) if scheduler is not None else None
    for name, inst in instances.items():
        if getattr(inst, '_slot_release', None) is None:
            continue
        try:
            _pool = None
            if pools is not None:
                _pool = pools.get(getattr(inst, '_slot_key', None))
            release_slot_permit(inst, name, action='drop-park',
                                context='stack park', pool=_pool)
        except Exception as e:  # noqa: BLE001 — a failed permit release must not abort the park
            logger.debug('[STACK_SWAP] slot release failed for %s (non-critical): %s', name, e)


def _clear_pool_state(pool) -> None:
    """Empty the pool's live fleet containers (parked → pool is empty).

    Runs with each guard acquired in turn, never nested, mirroring ``reset_pool`` /
    the restore-side dismiss: ``_pool_lock`` for the instance dicts + terminated
    sets, ``_children_lock`` for the child graph, ``_execution._state_lock`` for the
    active call stack, ``_queue_lock`` for the message queues. Locks are lookups with
    a benign ``threading.Lock()`` default so a double lacking a guard is not crashed
    by a clear. Does NOT touch threads or slot machinery — those are handled by the
    tracker drain (M4) and slot release (above), keeping the m2 no-thread-handle
    invariant intact.
    """
    with getattr(pool, '_pool_lock', threading.Lock()):
        instances = getattr(pool, 'instances', None)
        if instances is not None:
            instances.clear()
        for attr in ('instance_summaries', 'terminated_instances',
                     '_halted_instances', '_compression_halted'):
            target = getattr(pool, attr, None)
            if target is not None and hasattr(target, 'clear'):
                target.clear()
    with getattr(pool, '_children_lock', threading.Lock()):
        children = getattr(pool, 'children', None)
        if children is not None:
            children.clear()
    execution = getattr(pool, '_execution', None)
    if execution is not None:
        stack = getattr(execution, 'active_stack', None)
        if stack is not None and hasattr(stack, 'clear'):
            with getattr(execution, '_state_lock', threading.Lock()):
                stack.clear()
    with getattr(pool, '_queue_lock', threading.Lock()):
        queues = getattr(pool, 'message_queues', None)
        if queues is not None:
            queues.clear()


def park_active_stack(
    pool,
    *,
    trigger: str = 'swap',
    stack_id: Optional[str] = None,
    grace_seconds: Optional[float] = None,
    kv_saver=None,
    sleeper=time.sleep,
    clock=time.monotonic,
    persist_active: bool = False,
) -> Optional[SnapshotEnvelope]:
    """Public park entry — BUG_0483 A1 (§9.4) serializes it behind the per-pool
    swap barrier: a second concurrent park from another thread short-circuits to
    ``None`` (idempotent no-op) instead of interleaving two barriers over one
    pool. Same-thread re-entry (``swap_stack`` -> park) proceeds. See
    :func:`_swap_guarded`; the full park sequence is documented on
    :func:`_park_active_stack_impl`."""
    with _swap_guarded(pool) as owned:
        if not owned:
            return None
        return _park_active_stack_impl(
            pool, trigger=trigger, stack_id=stack_id, grace_seconds=grace_seconds,
            kv_saver=kv_saver, sleeper=sleeper, clock=clock, persist_active=persist_active)


def _park_active_stack_impl(
    pool,
    *,
    trigger: str = 'swap',
    stack_id: Optional[str] = None,
    grace_seconds: Optional[float] = None,
    kv_saver=None,
    sleeper=time.sleep,
    clock=time.monotonic,
    persist_active: bool = False,
) -> Optional[SnapshotEnvelope]:
    """Park the active stack into a snapshot and empty the pool, readying a swap.

    Sequence (all gated on ``ENABLE_STACK_SWAP``; returns ``None`` when off):
      1. Latch the turn-boundary swap event so every run loop stops at its next
         boundary (cooperative, work preserved).
      2. Grace window (``settings.SNAPSHOT_GRACE_SECONDS``): wait for in-flight turns
         to reach that boundary. If they do, the swap is clean.
      3. On expiry, force-halt every still-in-flight turn: kill its background tools
         on the spot, discard the turn at the last coherent point, inject the
         standard killed-tool-result — then CONTINUE (never a ``SnapshotTimeoutError``
         rejection) (D-GRACE / D-KILLED).
      4. Drain all instances' async tasks via the real trackers + executor shutdown.
      5. Capture the fleet snapshot, embed it as the stack's root session-file
         ``stack_state``, release held slots, and clear the pool. The in-memory
         envelope is returned so ``swap_stack`` can roll back to it without a
         re-read.

    Args:
        pool: The live ``AgentPool``.
        trigger: Snapshot trigger label (``'swap'`` by default).
        stack_id: Stack key; defaults to the root/active-stack head (capture decides).
        grace_seconds: Override the grace window (tests); ``None`` → settings value.
        kv_saver: Injectable KV saver, forwarded to ``capture_fleet_snapshot``.
        sleeper / clock: Time seams so the grace window is testable without real waits.
        persist_active: when True, persist ``active_stack_id`` to ``env.stack_id``
            instead of clearing it, marking this parked stack as the durable resume
            point for the next boot (BUG_0461). Job-swap / runtime-swap callers leave it
            False so a crash mid-swap reconciles via ``reconcile_job_boot``.
    """
    if not settings.ENABLE_STACK_SWAP:
        logger.debug('[STACK_SWAP] park requested but ENABLE_STACK_SWAP is off — no-op')
        return None

    # 1. Latch the swap so running turns wind down at their next boundary (M6).
    latch = _swap_latch(pool)
    if latch is not None:
        latch.set()

    # 2. Bounded grace window. Read the knob AT CALL time so a flipped setting takes
    #    effect immediately and the off-path never reads it.
    grace = settings.SNAPSHOT_GRACE_SECONDS if grace_seconds is None else grace_seconds
    deadline = clock() + max(0.0, grace)
    while True:
        inflight = _inflight_turn_instances(pool)
        if not inflight or clock() >= deadline:
            break
        sleeper(min(0.05, max(0.0, deadline - clock())))
    inflight = _inflight_turn_instances(pool)  # final sweep: who is still wedged?

    # 3. Force-halt + discard each still-wedged turn (D-GRACE / D-KILLED).
    # Only the names THIS park newly added to _halted_instances are transient (the run
    # loop is already stopped at the swap boundary); propagating them into the snapshot
    # re-halts the RESTORED instance and rejects every new turn (BUG_0377). A name that
    # was already halted before this park is a genuine durable halt and must be kept.
    forced_new = set()
    if inflight:
        active_stack_now = [(n, d) for n, d in getattr(pool, 'active_stack', [])]
        instances_now = dict(getattr(pool, 'instances', {}))
        blocked_parents = {
            e['parent'] for e in _blocking_edges(instances_now, active_stack_now)
            if isinstance(e, dict) and 'parent' in e
        }
        logger.debug('[STACK_SWAP] grace window (%.1fs) expired for %d in-flight turn(s), '
                     'force-halting: %s', grace, len(inflight),
                     [i.instance_name for i in inflight])
        suspend_enabled = getattr(settings, 'SUSPEND_NESTED_CHAIN_ON_PARK', False)
        leaf_name = None
        suspend_leaf = False
        if suspend_enabled:
            chain_root = active_stack_now[0][0] if active_stack_now else _root_instance_name(instances_now)
            chain = _single_active_child_chain(instances_now, chain_root)
            leaf_name = chain[-1]
            inflight_names = {i.instance_name for i in inflight}
            # Suspend the working end of a nested call_agent chain: the leaf must be
            # in-flight AND have an ACTIVE ancestor to unwind back to. "Active" means
            # RUNNING / SLEEPING / COMPLETING — an ancestor blocked (SLEEPING) on the
            # leaf's result is exactly the real nested shape, so an all-SLEEPING
            # ancestor chain must still suspend (the leaf's real answer has a parent
            # call_agent to land in). A lone in-flight instance whose parent is already
            # IDLE / parked out of turn has no active ancestor to resume, so it keeps
            # the legacy force-halt+discard it is contracted to.
            from agent_cascade.agent_instance import AgentState
            _active_states = (AgentState.RUNNING, AgentState.SLEEPING, AgentState.COMPLETING)
            suspend_leaf = (
                leaf_name in inflight_names
                and any(
                    getattr(instances_now.get(n), 'state', None) in _active_states
                    for n in chain[:-1]
                )
            )
        for inst in inflight:
            if suspend_leaf and inst.instance_name == leaf_name:
                # Working end of the chain: suspend (leave its trailing tool call open +
                # record it) instead of discarding, so the resume path re-dispatches it.
                _suspend_turn(pool, inst, inst.instance_name)
                continue
            if inst.instance_name in blocked_parents:
                # Blocked ancestor sitting patiently on its open call_agent: do NOT
                # force-halt it. Collapsing it to IDLE here trashes a waiting session —
                # it must be captured RUNNING and restored RUNNING, with its call_agent
                # still open. Its wedged thread unwinds via the swap latch + pool clear
                # (same as a SLEEPING ancestor, which never reaches this loop at all), and
                # its tools are torn down fleet-wide in step 4; its open call_agent is
                # never closed. The chain resolves naturally once the leaf is re-kicked.
                continue
            # Only a non-ancestor wedged turn reaches here (leaf suspended / blocked
            # ancestors `continue`d above). Force-halt it outright — no call_agent to skip.
            n = _force_halt_turn(pool, inst, inst.instance_name)
            if n:
                forced_new.add(n)
        # Single informative report of the force-halt event (pre-loop is DEBUG only).
        logger.warning('[STACK_SWAP] force-halted %d in-flight instance(s): %s '
                       '(newly-forced excluded from snapshot: %s)',
                       len(inflight), [i.instance_name for i in inflight], sorted(forced_new))

    # 4. Drain async tasks fleet-wide via the real APIs (M4).
    drained = sorted(set(dict(getattr(pool, 'instances', {})).keys()))
    _drain_async_tasks(pool, drained)

    # 5. Capture the snapshot (read-only copy-out) — this is the retained-in-memory
    #    envelope used for rollback if the subsequent activation fails.
    env = capture_fleet_snapshot(pool, trigger=trigger, stack_id=stack_id, kv_saver=kv_saver,
                                 exclude_halted=forced_new, pop_approvals=True)
    if env is None:
        # capture_fleet_snapshot is itself gated; a flip between our gate check and here
        # (or an empty pool) yields None. The fleet was latched + any wedged turns force-
        # halted but NOT cleared, so callers (swap_stack) un-latch and abort rather than
        # activate into a half-parked pool with no rollback envelope.
        logger.warning('[STACK_SWAP] capture returned None during park — returning None '
                       'for caller to un-latch and abort (pool NOT cleared)')
        return None

    # Persist the envelope as the stack's root session file's ``stack_state`` (BUG_0478):
    # the session file replaces the old snapshots/ dir + registry as the durable artifact.
    # Best-effort and gated, so it never aborts the park.
    _write_stack_state(pool, env)

    # Release sticky-slot permits before emptying the fleet, using the instance objects
    # we are about to drop (still in the pool at this point).
    _release_held_slots(pool, dict(getattr(pool, 'instances', {})))

    # Flush a telemetry checkpoint so the outgoing stack's running totals survive
    # this swap (and any later process restart) no matter how this process ends.
    # Done BEFORE clearing pool state, while the collector still tracks the source
    # stack — this is the continuity guarantee for the next resume/swap-back.
    telem = getattr(pool, 'telemetry', None)
    if telem is not None and hasattr(telem, 'write_checkpoint'):
        try:
            telem.write_checkpoint()
        except Exception:
            logger.exception('[STACK_SWAP] telemetry write_checkpoint failed before park')

    # Empty the pool; the swap event stays latched until activation clears it so any
    # straggler thread cannot resume into the now-empty (or target) pool mid-swap.
    _clear_pool_state(pool)
    if persist_active:
        # BUG_0461: mark the freshly-parked stack as the durable resume point so boot's
        # load_boot_stack re-hydrates it. The persisted pointer stays coherent with the
        # stack_state just embedded in its root session file.
        _persist_active_stack(env.stack_id)
    else:
        _persist_active_stack(None)
    logger.info('[STACK_SWAP] parked stack %s (%d instance(s), snapshot %s)',
                env.stack_id, len(env.instances), env.snapshot_id)
    return env


def normalize_boot_restore_states(pool) -> None:
    """A boot-restore has NO live run threads (unlike a runtime swap), so any
    restored instance left in a live-run state (RUNNING/SLEEPING/COMPLETING) is STALE —
    the engine's IDLE->RUNNING entry guard would reject the first run and strand queued
    messages (the UI shows the root "idle" while its internal state is RUNNING).

    Normalize live-run states to IDLE (TERMINATED kept verbatim). This is the
    boot-restore exception to phase 5b's "never blanket" rule, which is correct for
    runtime swaps (where the live run threads continue) but not for a fresh boot
    (where they do not).

    Freeze-the-stack resume members are EXCLUDED (skipped): their SLEEPING landing is
    the frozen state the re-drive driver owns, and this pass runs AFTER activate_stack
    (the envelope is gone), so the skip keys on the DURABLE captured field mirrored
    onto the instance at restore — never on live state.
    """
    skip_names = _freeze_resume_names(pool)
    _normalize_restored_run_states(pool, reason='boot-restore', skip_names=skip_names)


def activate_stack(pool, envelope: SnapshotEnvelope, *, gate_checked: bool = False,
                   normalize_states: bool = False,
                   resume_on_activate: bool = False) -> None:
    """Activate a parked stack by rehydrating ``envelope`` into the (empty) pool.

    Thin, gated wrapper around :func:`restore_fleet_snapshot` that also re-points the
    persisted active-stack pointer and clears the swap latch so the newly active
    stack's run loops start running. Assumes the pool is empty (as park leaves it) —
    the restore's name-collision gate is the backstop if it is not. Raises whatever
    restore raises (``SnapshotIntegrityError`` / ``ValueError``) for the caller's
    rollback.

    ``gate_checked=True`` (used by :func:`swap_stack`, which has already confirmed the
    feature is enabled at entry) skips the off-state early-return so a runtime flag flip
    mid-swap can never turn an activation into a silent no-op that leaves the pool empty
    while logging success (M2 "under no condition").

    ``normalize_states=True`` is forwarded to :func:`restore_fleet_snapshot` to normalize
    restored live-run states to IDLE (Phase 5e). Used by the job-interruption restore
    (:func:`agent_cascade.job_driver.run_job`), whose park force-halted every run thread;
    true stack swaps keep it ``False``.

    ``resume_on_activate=True`` hands freeze-the-stack re-driving to a background driver
    (the headless kick is a blocking full turn, so it must never run inline on the caller's
    thread) for envelope members captured mid-turn (``park_state == REISSUE``). Call sites that own
    the resumed stack's continuation pass it explicitly (boot, swap target, UI stack-resume,
    headless job restore); the swap ROLLBACK activation must NOT pass it.
    """
    if not gate_checked and not settings.ENABLE_STACK_SWAP:
        logger.debug('[STACK_SWAP] activate requested but ENABLE_STACK_SWAP is off — no-op')
        return

    restore_fleet_snapshot(pool, envelope, normalize_states=normalize_states)

    _persist_active_stack(envelope.stack_id)
    # Re-point telemetry at the now-active stack so its aggregates track whichever
    # stack is live (per-stack continuity). This single hook covers boot-resume and
    # runtime swap; attach_session is idempotent, so the normal boot (which already
    # opened this stack's keyed file in the collector __init__) is a no-op. The swap
    # rollback path re-invokes this function with the source envelope, so telemetry
    # follows the pool back to the source without a separate hook.
    telem = getattr(pool, 'telemetry', None)
    if telem is not None and settings.ENABLE_STACK_SWAP and hasattr(telem, 'attach_session'):
        try:
            telem.attach_session(envelope.stack_id)
        except Exception:
            logger.exception('[STACK_SWAP] telemetry attach_session(%s) failed', envelope.stack_id)
    # Clear the latch so the activated stack begins executing again.
    latch = getattr(pool, '_pending_swap_event', None)
    if latch is not None:
        latch.clear()
    logger.info('[STACK_SWAP] activated stack %s (%d instance(s))',
                envelope.stack_id, len(envelope.instances))
    # Freeze-the-stack re-drive hand-off: the driver is the SOLE wake source for members
    # captured mid-turn; it runs on its own thread (the headless kick is a blocking full
    # turn). Lazy import breaks the snapshot <-> park_resume <-> job_driver cycle.
    if resume_on_activate and settings.park_exact_preservation_active():
        if any(snap.park_state == ParkState.REISSUE.value
               for snap in envelope.instances.values()):
            from agent_cascade import park_resume
            park_resume.spawn_resume_driver(pool, envelope)
    # BUG_0494 post-swap health check (see park_resume.check_post_swap_health):
    # a non-REISSUE member restored SLEEPING with no live owner (typically a transient
    # Security advisor) would never be woken. Settle it IDLE and report. REISSUE
    # members are the driver's to wake, so they are excluded.
    if settings.park_exact_preservation_active():
        from agent_cascade import park_resume as _park_resume
        _park_resume.check_post_swap_health(pool, envelope)


def _prevalidate_target(pool, target_stack_id: str,
                        target_snapshot_id: Optional[str]) -> SnapshotEnvelope:
    """Load + integrity-check the target stack's embedded state WITHOUT touching the pool.

    All-or-nothing gate (M2): resolve the target's ROOT session file, load its embedded
    ``stack_state`` (schema validation via :func:`_envelope_from_stack_state`) and
    referenced-log integrity (via :func:`validate_envelope_integrity`) BEFORE any parking
    occurs. Raises ``ValueError`` (missing/malformed state) or ``SnapshotIntegrityError``
    (missing/truncated log) so an invalid target is rejected with the active stack
    untouched. Returns the reconstructed envelope on success.
    """
    _path, sf = _find_root_session_for_stack(pool, target_stack_id)
    if sf is None or not sf.stack_state:
        raise ValueError(
            f'target stack {target_stack_id!r} has no embedded snapshot '
            f'{'with id ' + repr(target_snapshot_id) if target_snapshot_id else ''}'
        )
    envelope = _envelope_from_stack_state(sf.stack_state)   # schema/version validation
    validate_envelope_integrity(envelope)                   # log-integrity gate (refinement 4)
    if envelope.stack_id != target_stack_id:
        raise SnapshotIntegrityError(
            f'target snapshot {envelope.snapshot_id!r} belongs to stack '
            f'{envelope.stack_id!r}, not {target_stack_id!r}'
        )
    if target_snapshot_id is not None and envelope.snapshot_id != target_snapshot_id:
        raise ValueError(
            f'target stack {target_stack_id!r} has no snapshot {target_snapshot_id!r} '
            f'(only {envelope.snapshot_id!r} is embedded)')
    return envelope


def swap_stack(
    pool,
    target_stack_id: str,
    target_snapshot_id: Optional[str] = None,
    *,
    trigger: str = 'swap',
    **park_kwargs,
) -> None:
    """Public swap entry — BUG_0483 A1 (§9.4) serializes it behind the per-pool
    swap barrier: a second concurrent swap/park from another thread short-circuits
    (idempotent no-op) instead of interleaving barriers over one pool. The
    pre-validate-before-park guarantee and the rollback contract are documented on
    :func:`_swap_stack_impl`. The inner ``park_active_stack`` call is a same-thread
    re-entry and proceeds under the same barrier ownership.
    """
    with _swap_guarded(pool) as owned:
        if not owned:
            return
        _swap_stack_impl(pool, target_stack_id, target_snapshot_id,
                         trigger=trigger, **park_kwargs)


def _swap_stack_impl(
    pool,
    target_stack_id: str,
    target_snapshot_id: Optional[str] = None,
    *,
    trigger: str = 'swap',
    **park_kwargs,
) -> None:
    """Atomically park the active stack and activate ``target_stack_id``.

    Guarantee (M2): the target is pre-validated BEFORE the source is parked, and any
    failure during target activation rolls back by re-activating the source — the
    pool is never left empty. ``park_active_stack`` is never used to "retry" a bad
    target; it is only reached once the target is known-good.

    Raises:
        ValueError / SnapshotIntegrityError: target pre-validation failed — the active
        stack was never parked, so the pool is exactly as it was.
        The original activation error (after rollback): target activation failed; the
        source stack has been restored.
    """
    if not settings.ENABLE_STACK_SWAP:
        logger.debug('[STACK_SWAP] swap requested but ENABLE_STACK_SWAP is off — no-op')
        return

    from agent_cascade.session_state_store import load_active_stack_id
    active_id = load_active_stack_id() or None

    # A self-swap would park the LIVE active stack just to "swap" it back onto itself,
    # silently discarding unsnapshotted live turns -- almost always a caller
    # misconfiguration, not intent. Reject it before any parking happens, at WARNING so
    # it is visible rather than swallowed. (Off-path unaffected: this is after the
    # ENABLE_STACK_SWAP gate.)
    if target_stack_id == active_id:
        logger.warning(
            '[STACK_SWAP] swap(%r) rejected: target is already the active stack — a '
            'self-swap would discard live unsnapshotted turns (no-op)', target_stack_id,
        )
        return

    # 1. Pre-validate the target BEFORE parking the source (M2 all-or-nothing).
    #    Raises here with the active stack fully intact.
    target_env = _prevalidate_target(pool, target_stack_id, target_snapshot_id)

    source_stack_id = active_id

    # 2. Park the active stack; retain the envelope in memory for rollback.
    source_env = park_active_stack(pool, trigger=trigger, stack_id=source_stack_id, **park_kwargs)
    if source_env is None:
        # The source could not be snapshotted (e.g. capture gated off by a runtime flip,
        # or nothing to park). We must NOT activate the target into a half-parked pool,
        # because that path has no rollback envelope. Un-latch the still-present fleet so
        # it resumes, then abort before touching the active-stack pointer. Pool is never
        # left empty.
        latch = getattr(pool, '_pending_swap_event', None)
        if latch is not None:
            latch.clear()
        raise SnapshotIntegrityError(
            'stack-swap aborted: the active stack could not be parked into a snapshot, so '
            'the swap cannot proceed with a rollback guarantee (active stack left intact)'
        )
    if source_stack_id is None:
        source_stack_id = source_env.stack_id
    _persist_active_stack(None)

    # 3. Activate the target; roll back to the source on ANY error. Activations are
    #    gate_checked so a mid-swap flag flip cannot silently no-op and empty the pool.
    #    The TARGET activation owns the resumed stack's continuation (freeze-the-stack
    #    re-drive); the ROLLBACK below deliberately does NOT — it re-parks the source
    #    intact, it does not re-drive it.
    try:
        activate_stack(pool, target_env, gate_checked=True, normalize_states=True,
                       resume_on_activate=True)
    except Exception:
        logger.exception('[STACK_SWAP] target %s activation failed — rolling back to source %s',
                         target_stack_id, source_stack_id)
        # Drop any partial target residue so the source rehydration lands on a clean pool.
        _clear_pool_state(pool)
        # Re-activate the source from the retained in-memory envelope (no disk re-read),
        # guaranteeing the pool is never left empty.
        try:
            activate_stack(pool, source_env, gate_checked=True, normalize_states=True)
        except Exception:
            logger.critical('[STACK_SWAP] source %s rollback re-activation FAILED — pool may be '
                            'left empty; manual recovery required', source_stack_id, exc_info=True)
            raise
        _persist_active_stack(source_stack_id)
        raise


# ── Stack operations (Phase S5) ──────────────────────────────────────────────

def list_stacks(pool) -> Dict[str, Any]:
    """Return the active stack id plus every parked stack's embedded state and details (read-only).

    The stack set is the ROOT session files carrying a non-empty ``stack_state`` (BUG_0478).
    The shape mirrors the REST ``GET /api/stacks`` contract and is the single
    source the REST, WS and Telegram surfaces render from, so they never drift. Each stack
    holds at most ONE snapshot now (the newest embedded state) — the plural ``snapshots``
    wire key is preserved deliberately and carries a single entry.
    """
    from agent_cascade.session_state_store import load_active_stack_id
    from agent_cascade.session_caption import read_session_caption
    from agent_cascade.agent_identity import strip_birth_stamp

    active_id = load_active_stack_id() or None
    stacks_dict: Dict[str, List[str]] = {}
    details_dict: Dict[str, Dict[str, Any]] = {}
    newest_created: Dict[str, float] = {}

    for _path, sf in _iter_root_session_files(pool):
        raw = sf.stack_state
        if not isinstance(raw, dict) or not raw:
            continue
        stack_id = raw.get('stack_id') or sf.instance_name
        try:
            env = _envelope_from_stack_state(raw)
            validate_envelope_integrity(env)
        except Exception:
            continue
        if stack_id in newest_created and newest_created[stack_id] > env.created_at:
            continue  # keep the newest embedded state when two manifests claim a stack

        display_name = strip_birth_stamp(stack_id) or stack_id
        root_snap = None
        for _name, isnap in env.instances.items():
            ident = isnap.identity or {}
            if not ident.get('parent_instance'):
                root_snap = isnap
                break
        if root_snap is None and env.instances:
            root_snap = next(iter(env.instances.values()))

        if root_snap is not None:
            dname = (root_snap.identity or {}).get('display_name')
            if dname:
                display_name = dname

        caption = ''
        if root_snap is not None and root_snap.log and root_snap.log.get('path'):
            caption = read_session_caption(Path(root_snap.log['path']))

        newest_created[stack_id] = env.created_at
        stacks_dict[stack_id] = [env.snapshot_id]
        details_dict[stack_id] = {
            'display_name': display_name,
            'instance_count': len(env.instances),
            'latest_snapshot_at': env.created_at,
            'snapshots': [{
                'snapshot_id': env.snapshot_id,
                'created_at': env.created_at,
                'trigger': env.trigger,
                'caption': caption,
            }],
        }

    # The active stack always appears, even before it has parked/embedded anything
    # (freshly registered root) — preserves the old "active id is always listed" contract.
    if active_id and active_id not in stacks_dict:
        stacks_dict[active_id] = []
        details_dict[active_id] = {
            'display_name': strip_birth_stamp(active_id) or active_id,
            'instance_count': 0,
            'latest_snapshot_at': 0.0,
            'snapshots': [],
        }

    return {
        'active_stack_id': active_id,
        'stacks': stacks_dict,
        'details': details_dict,
        'enabled': bool(settings.ENABLE_STACK_SWAP),
    }


def snapshot_stack(pool, stack_id: Optional[str] = None, *,
                   trigger: str = 'user', kv_saver=None,
                   retain_cell: Optional[Iterable[str]] = None,
                   only_streaming: bool = False) -> Optional[Dict[str, Any]]:
    """Capture a non-destructive fleet snapshot and embed it as the stack's ``stack_state``.

    Unlike :func:`park_active_stack`, this does NOT drain or clear the pool — it
    is a read-only copy-out the user can take while the fleet keeps running. The
    live fleet (the active stack) is captured; ``stack_id`` defaults to the root
    instance the capture derives. The envelope REPLACES any previously embedded
    state on the stack's ROOT session file (single-state model, BUG_0478 —
    multi-version history was dropped by product decision). Returns
    ``{'stack_id', 'snapshot_id'}``, or ``None`` when the capture yielded
    nothing (empty/gated pool)."""
    env = capture_fleet_snapshot(pool, trigger=trigger, stack_id=stack_id,
                                 kv_saver=kv_saver, retain_cell=retain_cell,
                                 only_streaming=only_streaming)
    if env is None:
        logger.debug('[STACK_OPS] snapshot requested but capture returned None (empty/gated pool)')
        return None
    # Embed the envelope as the stack's ROOT session file's ``stack_state`` (BUG_0478
    # single-state model): replaces any previous embedded state. Best-effort.
    _write_stack_state(pool, env)
    logger.info('[STACK_OPS] snapshotted stack %s (snapshot %s)', env.stack_id, env.snapshot_id)
    return {'stack_id': env.stack_id, 'snapshot_id': env.snapshot_id}


def delete_stack(pool, stack_id: str) -> Dict[str, Any]:
    """Delete a parked stack: its ROOT session file (carrying the embedded ``stack_state``).

    Rejects the active stack with :class:`ActiveStackDeletionError` (m4/409) — the
    caller must park or swap to another stack first. Only the session-file manifest is
    removed; the JSONL logs and KV files are left untouched (the JSONL is the source of
    truth, KV is a cache). Returns ``{'stack_id', 'removed_snapshots'}``.
    """
    from agent_cascade.session_state_store import load_active_stack_id
    if stack_id == (load_active_stack_id() or None):
        raise ActiveStackDeletionError(
            f"cannot delete active stack {stack_id!r}; park or swap to another stack first")
    path, sf = _find_root_session_for_stack(pool, stack_id)
    if sf is None:
        raise ValueError(f'unknown stack {stack_id!r}')
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.debug('[STACK_OPS] could not remove session file %s: %s', path, exc)
        raise
    logger.info('[STACK_OPS] deleted stack %s (session file %s)', stack_id, path.name)
    return {'stack_id': stack_id, 'removed_snapshots': 1}


def delete_snapshot(pool, stack_id: str, snapshot_id: str) -> Dict[str, Any]:
    """Clear a stack's embedded snapshot (single-state model, BUG_0478).

    There is at most ONE snapshot per stack now — the embedded ``stack_state``. Clearing
    it detaches the stack's restorable state; KV files and JSONL logs are left untouched
    (KV is a cache, the JSONL log is the source of truth). Returns
    ``{'stack_id', 'snapshot_id', 'removed_stack': True}``.
    """
    from datetime import datetime

    from agent_cascade.session_file import locked_session_rmw, write_session_file

    # BUG_0483 A7 (§9.5): resolve -> validate -> clear -> write is ONE locked RMW
    # pass on the pool's sessions dir — the same dir _find_root_session_for_stack
    # scans — so the check and the clear-write cannot interleave with a concurrent
    # manifest writer. A ValueError from the mutator propagates unchanged.
    def _rmw() -> Dict[str, Any]:
        _path, sf = _find_root_session_for_stack(pool, stack_id)
        if sf is None:
            raise ValueError(f'unknown stack {stack_id!r}')
        raw = sf.stack_state
        if not isinstance(raw, dict) or not raw:
            raise ValueError(f'unknown stack {stack_id!r}')
        if raw.get('snapshot_id') != snapshot_id:
            raise ValueError(f'unknown snapshot {snapshot_id!r} in stack {stack_id!r}')
        sf.stack_state = {}
        sf.last_update = datetime.now().isoformat()
        write_session_file(sf, _path.parent)
        return {'stack_id': stack_id, 'snapshot_id': snapshot_id, 'removed_stack': True}

    return locked_session_rmw(_sessions_dir(pool), _rmw)


def _autosave_guard(pool, instance_name: str) -> Optional[threading.Lock]:
    """Common gate for the two autosave entrypoints: root-only, not-swap-parked, lock acquired.

    Returns the ACQUIRED lock on success, or ``None`` if the caller should early-return.
    The lazy lock creation and acquire ordering are identical to the inlined code they replace.
    """
    inst = getattr(pool, 'get_instance', lambda _: None)(instance_name)
    if inst is None or getattr(inst, 'parent_instance', None) is not None:
        return None
    latch = getattr(pool, '_pending_swap_event', None)
    if latch is not None and latch.is_set():
        return None                       # a park/swap owns the fleet right now
    lock = getattr(pool, '_stack_autosave_lock', None)
    if lock is None:
        lock = threading.Lock()
        pool._stack_autosave_lock = lock
    if not lock.acquire(blocking=False):
        return None                       # a save is already in flight
    return lock


def maybe_autosave_on_task_end(pool, instance_name: str) -> None:
    """Root run end -> a session save. Never raises; no-op when not applicable.

    A save is a pure manifest, so it is safe while the rest of the fleet is still
    running (user decision: "stack save should support live swap"). There is no
    quiescence scan and no rotation — the finishing instance is simply the trigger.

    Only the instances that are actually streaming are snapshotted: ``instance_name``
    (whose stream just ended and whose retained session is the freshest) plus any
    other instance whose LLM stream is live. Idle siblings — including callers
    blocked on a ``call_agent`` child — are not saved; their sessions are no longer
    retained, so the save would either be refused or race the live stream.
    """
    if not (settings.ENABLE_STACK_SWAP and settings.SNAPSHOT_AUTOSAVE_ENABLED
            and settings.SNAPSHOT_TASK_END_AUTOSAVE_ENABLED):
        return
    lock = _autosave_guard(pool, instance_name)
    if lock is None:
        return
    try:
        started = time.perf_counter()
        snapshot_stack(pool, trigger='task_end', retain_cell={instance_name},
                       only_streaming=True)
        logger.info('[STACK_SWAP] task-end autosave took %.0fms',
                    (time.perf_counter() - started) * 1000)
    except Exception:
        logger.exception('[STACK_SWAP] task-end autosave failed (non-fatal)')
    finally:
        lock.release()


# ── Control-plane-only capture helpers (cadence / rollback) ──────────────────

def _no_kv_saver(instance, kv_cfg) -> None:
    """``kv_saver`` override that never writes KV.

    :func:`capture_fleet_snapshot` calls this instead of :func:`_save_streaming_kv`,
    so the multi-GB KV cache is never touched and every instance's ``kv`` block stays
    ``None`` — a control-plane-only snapshot by construction. The expensive save path
    is skipped entirely; only the cheap read-only predicate still runs.
    """
    return None


def maybe_autosave_on_cadence(pool, instance_name: str, turn_count: int) -> None:
    """Root-agent turn cadence -> a control-plane-only snapshot (kv=None). Never raises.

    The root run loop calls this once per turn with the root's ``_current_turn``; it
    captures only when ``turn_count`` is a multiple of ``SNAPSHOT_CADENCE_TURNS``. No-op
    unless ENABLE_STACK_SWAP, SNAPSHOT_AUTOSAVE_ENABLED and SNAPSHOT_CADENCE_TURNS > 0
    are all on AND the instance is the stack root. Reuses the task-end autosave lock so a
    cadence save never races a task-end/park save. Passes :func:`_no_kv_saver` so NO KV
    cache is written (control-plane-only by contract)."""
    cadence = settings.SNAPSHOT_CADENCE_TURNS
    if not (settings.ENABLE_STACK_SWAP and settings.SNAPSHOT_AUTOSAVE_ENABLED
            and cadence > 0) or turn_count <= 0 or turn_count % cadence != 0:
        return
    lock = _autosave_guard(pool, instance_name)
    if lock is None:
        return
    try:
        snapshot_stack(pool, trigger='cadence', kv_saver=_no_kv_saver)
    except Exception:
        logger.exception('[STACK_SWAP] cadence autosave failed (non-fatal)')
    finally:
        lock.release()


# ── Boot-repair (Feature 2) ──────────────────────────────────────────────────

# Soft blocks that a corrupt snapshot can be salvaged by resetting to an empty
# container. ``state`` is handled specially (must carry a valid AgentState name) and
# ``identity``/``log`` are NON-repairable and deliberately excluded here.
_REPAIRABLE_SOFT_BLOCKS = (
    'clocks', 'compression', 'system_prompt', 'token_counters', 'budget',
    'loop_detection', 'mcp', 'memory_hints', 'llm_override',
)


def _repair_snapshot_instance(snap: 'InstanceSnapshot') -> Optional[List[str]]:
    """Repair one instance snapshot's blocks in place. Returns the names of blocks that
    were reset, or ``None`` when the instance is unrecoverable.

    identity and log are NON-repairable: the instance name keys the restore and the
    JSONL log is the single source of truth for message content, so a corrupt one
    makes the whole snapshot unsafe to restore. A corrupt ``state`` block is reset to a
    valid IDLE block (restore indexes ``AgentState[snap.state['state']]`` strictly, so
    an empty dict would crash it); every other soft block that is present-but-wrong-typed
    (lets ``from_dict`` pass but would crash restore later) is reset to ``{}``. KV is left
    untouched — boot-repair restores existing snapshots verbatim where possible.
    """
    ident = snap.identity
    if (not isinstance(ident, dict)
            or not isinstance(ident.get('instance_name'), str)
            or not ident.get('instance_name')):
        return None
    if validate_log_reference(snap.log):  # returns a reason string on failure
        return None

    repaired: List[str] = []
    try:
        _validate_state_block(snap.state)
    except (ValueError, KeyError):
        snap.state = {
            'state': 'IDLE', 'is_terminated': False,
            'terminated_reason': None, 'restricted_shell': False,
            'effort_level_override': None, 'auto_effort_score': None,
        }
        repaired.append('state')

    for block_name in _REPAIRABLE_SOFT_BLOCKS:
        if not isinstance(getattr(snap, block_name, None), dict):
            setattr(snap, block_name, {})
            repaired.append(block_name)

    return repaired


def repair_snapshot(envelope: 'SnapshotEnvelope') -> Optional['SnapshotEnvelope']:
    """Best-effort salvage of a partially-corrupt envelope for the boot-restore path.

    Validates each instance's blocks individually. Blocks that pass are kept verbatim;
    blocks that fail are replaced with safe, restorable defaults. ``identity`` and
    ``log`` are non-repairable, so if any instance has a corrupt one this returns
    ``None`` and the caller falls back to legacy log replay. Repairs mutate ``envelope``
    in place; returns it on success, ``None`` if any instance is unrecoverable. The
    caller must still run the log integrity gate afterwards.
    """
    if not isinstance(envelope, SnapshotEnvelope) or not envelope.instances:
        return None
    repaired_blocks: Dict[str, List[str]] = {}
    for name, snap in envelope.instances.items():
        repaired = _repair_snapshot_instance(snap)
        if repaired is None:
            logger.warning(
                '[STACK_SWAP] boot snapshot unrecoverable: instance %s has a corrupt '
                'identity/log block (non-repairable) - falling back to log replay', name)
            return None
        if repaired:
            repaired_blocks[name] = repaired

    if repaired_blocks:
        logger.warning('[STACK_SWAP] boot snapshot partially repaired (stack %s): reset '
                       'corrupt block(s) to safe defaults: %s',
                       envelope.stack_id, repaired_blocks)
    return envelope


# ── Rollback (Feature 3) ─────────────────────────────────────────────────────

def rollback_to_snapshot(pool, stack_id: str, *, index: int = -1) -> Dict[str, Any]:
    """Roll the fleet back to the stack's embedded snapshot — control-plane only, NEVER restores KV.

    Single-state model (BUG_0478): each stack holds only its NEWEST frozen state in its
    root session file's ``stack_state``, so a rollback is a plain re-activate of that one
    state (the ``index`` history parameter is retained for signature compatibility and
    only ``index in (-1, 0)`` is accepted — they select the same single snapshot). Loads,
    repairs and re-validates the target, blanks every KV block (rollback never touches
    KV), then rehydrates via :func:`restore_fleet_snapshot` — which is all-or-nothing
    (it validates name collisions/log state BEFORE mutating), so a failed rollback leaves
    the pool untouched. Raises ``ValueError`` for an unknown stack or a bad index, and
    :class:`SnapshotIntegrityError` when the target is not safely restorable (e.g. it
    collides with live instances of the active stack — park or swap away first).
    Returns ``{'stack_id', 'snapshot_id', 'index'}``.

    Note: this is a *control-plane reset + forward catch-up*, not a point-in-time content
    rollback — the tail-replay reads the log's current EOF, so restoring an older snapshot
    re-advances to the live count (correct for boot/crash recovery). For a true content
    rollback, truncate the JSONL tail (remove lines after the target) and reload.
    """
    if not settings.ENABLE_STACK_SWAP:
        raise ValueError('snapshot rollback requires ENABLE_STACK_SWAP')
    if index not in (-1, 0):
        raise ValueError(
            f'rollback index {index} out of range (the single-state model holds only the '
            f'newest snapshot; use index -1 or 0)') from None
    _path, sf = _find_root_session_for_stack(pool, stack_id)
    if sf is None or not sf.stack_state:
        raise ValueError(f'unknown stack {stack_id!r}')

    env = _envelope_from_stack_state(sf.stack_state)
    repaired = repair_snapshot(env)
    if repaired is None:
        raise SnapshotIntegrityError(f'snapshot {env.snapshot_id} is not repairable')
    validate_envelope_integrity(env)
    for snap in env.instances.values():
        snap.kv = None           # rollback is control-plane only — never restore KV
    restore_fleet_snapshot(pool, env)
    _persist_active_stack(stack_id)
    logger.info('[STACK_OPS] rolled back stack %s to snapshot %s', stack_id, env.snapshot_id)
    return {'stack_id': stack_id, 'snapshot_id': env.snapshot_id, 'index': index}
