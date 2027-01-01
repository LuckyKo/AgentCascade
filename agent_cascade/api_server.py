"""
API Server for AgentCascade Multi-Agent Framework

WebSocket + REST API that replaces the Gradio WebUI.
Any frontend (HTML/JS, Electron, etc.) can connect to control the agents.

WebSocket protocol (all JSON):
  Client → Server:
    {"type": "message", "text": "...", "agent_index": 0, "session_name": "..."}
    {"type": "stop"}
    {"type": "retry"}
    {"type": "reset"}
    {"type": "approve", "request_id": "..."}
    {"type": "reject", "request_id": "...", "reason": "..."}
    {"type": "edit_message", "index": N, "content": "new text"}
    {"type": "delete_messages", "indices": [N, M, ...]}
    {"type": "select_agent", "index": N}
    {"type": "set_session_name", "name": "..."}
    {"type": "inject", "text": "..."}

  Server → Client:
    {"type": "state",  ...full state snapshot...}
    {"type": "done",   ...final state snapshot...}
    {"type": "error",  "message": "..."}
    {"type": "approvals", "approvals": [...]}
"""

import argparse
import asyncio
import base64
import copy
import json
import os
import signal
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Set

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:
    # Builder functions annotate '-> "APIRouter"' (quoted: the concrete router type is
    # only needed for static checkers; fastapi.APIRouter is imported function-locally).
    from fastapi import APIRouter

from agent_cascade import settings
from agent_cascade.agent_identity import strip_birth_stamp
from agent_cascade.llm.schema import CONTENT, ROLE, SYSTEM, Message
from agent_cascade.prompts.dna import COMPRESSION_MARKER  # noqa: F401 (re-export)
from agent_cascade.session_state_store import DEFAULT_SESSION_NAME
from agent_cascade.settings import (AGENT_IDLE_CHECK_INTERVAL, AGENT_IDLE_TIMEOUT,
                                    DEFAULT_AFK_ENABLED, DEFAULT_AFK_MESSAGE,
                                    DEFAULT_AUTO_SECURITY, DEFAULT_CODE_CHAR_LIMIT,
                                    DEFAULT_GREP_CHAR_LIMIT, DEFAULT_GREP_SPILLOVER,
                                    DEFAULT_LIST_DIR_CHAR_LIMIT, DEFAULT_LLM_API_BASE,
                                    DEFAULT_LLM_API_KEY, DEFAULT_LLM_MODEL, DEFAULT_LLM_TIMEOUT,
                                    DEFAULT_MAX_OUTPUT_TOKENS, DEFAULT_MEMORY_HINT_COOLDOWN_SECONDS,
                                    DEFAULT_MEMORY_HINT_ENABLED, DEFAULT_MEMORY_HINT_MAX_ENTRIES,
                                    DEFAULT_MEMORY_HINT_QUERY_CHARS,
                                    DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_ENABLED,
                                    DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_THRESHOLD,
                                    DEFAULT_MEMORY_HINT_SKILL_QUERY_CHARS,
                                    DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_BAND,
                                    DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_GATE,
                                    DEFAULT_MEMORY_HINT_SKILL_SUGGESTIONS,
                                    DEFAULT_MEMORY_HINT_SKILL_THRESHOLD,
                                    DEFAULT_MEMORY_HINT_THRESHOLD, DEFAULT_READ_FILE_MAX_CHARS,
                                    DEFAULT_SHELL_CHAR_LIMIT, DEFAULT_SKILL_AUTO_INVALIDATE_ENABLED,
                                    DEFAULT_STOP_SEQUENCES, DEFAULT_TOOL_RESULT_MAX_CHARS,
                                    DEFAULT_WILD_READ_TRUNCATION_CHARS, DEFAULT_WORKSPACE,
                                    AFK_MODE_DEFAULT, PoolSettings,
                                    SKILL_ACTIVE_MAX_CAP, SKILL_ACTIVE_MIN_CAP,
                                    SKILL_ACTIVE_TARGET_K, SKILL_ALWAYS_PROTECTED_DEFAULT,
                                    SKILL_CACHE_ACTIVE_ENABLED, SKILL_CACHE_COMMIT_ENABLED,
                                    SKILL_SCORE_SETTINGS, SYSTEM_AGENT_IDLE_TIMEOUT,
                                    CANDIDATE_GATE_SETTINGS, CANDIDATE_EXPIRY_POLICY,
                                    normalize_candidate_expiry_policy,
                                    clamp_skill_setting, format_skill_always_protected,
                                    normalize_afk_mode)
from agent_cascade.utils.atomic_json import _json_safe, atomic_write_json
from agent_cascade.utils.thinking_block import _CONTEXT_SUMMARY_RE  # noqa: F401 (re-export)
from agent_cascade.operation_manager import OperationManager
from agent_cascade.runtime_state import state as _runtime_state
from agent_cascade.log import logger

try:
    from agent_cascade.agents.user_agent import PENDING_USER_INPUT
except ImportError:
    PENDING_USER_INPUT = 'PENDING_USER_INPUT'

# Re-exports for backward compatibility
from agent_cascade.content_parse import _extract_system_message, _parse_multimodal_content
from agent_cascade.steering_provenance import SENDER_KIND_USER, enqueue_steering_message
from agent_cascade.path_security import _get_allowed_file_roots, _is_path_allowed, _is_within  # noqa: F401 (only _get_allowed_file_roots is a re-export; _is_path_allowed/_is_within are used in-module)

# Pre-compiled regexes moved to agent_cascade.utils.thinking_block

# Module-level lock shared by session helper functions and create_app() internals.
# Protects session state mutations (generation_id, generating, stop_requested).
session_lock = threading.Lock()

# Per-client WebSocket send timeout (seconds). Bounds each client's send in
# broadcast() so one slow/wedged client (e.g. a backgrounded tab or a full TCP
# buffer) cannot block the shared _sender_loop drain loop and stall every other
# client. On timeout the offending connection is closed and discarded.
WS_SEND_TIMEOUT = 5.0

# Recursion ceiling for /api/find_file: bounds walk stack/depth. Symlink loops are
# already handled independently by the realpath visited-set; this is a backstop for
# non-cyclic but very deep trees. Not env-tunable — raising it re-opens the unbounded-walk edge.
FIND_FILE_MAX_DEPTH = 12

# ── Media upload endpoint ────────────────────────────────────────────────────
# Generous server-side ceiling for a single media upload (transfer only). The
# per-modality save layer enforces the storage bound that actually matters
# (save_image_to_media rejects >10 MB post-encode); 100 MB just caps what the
# browser may push in one multipart request. Single source of truth.
MAX_MEDIA_UPLOAD_BYTES = 100 * 1024 * 1024

# Timeout validation bounds (seconds) for the image-gen config route. Single source
# of truth for the top-level (30-600s) and the sdcpp block (30-1800s) checks.
TIMEOUT_MIN_S = 30
TIMEOUT_MAX_S = 600
SDCPP_TIMEOUT_MAX_S = 1800

# ── Idle status heartbeat ────────────────────────────────────────────────────
# The frontend's `state.generating` is a one-way latch: it goes true on every
# stream_update and is only lowered by a full `state`/`done` frame or an `error`
# frame (web_ui/app.js). If the closing `done` frame for a run never reaches the
# client (slow client dropped by WS_SEND_TIMEOUT, handler throw, ...), the UI stays
# on "Generating..." until a manual page refresh — blocking new input (messages get
# injected into the "active" run) and disabling Continue/Retry.
# `_idle_status_loop` re-states the authoritative flag (plus per-instance liveness)
# in a tiny `status` frame whenever the socket has been quiet, so the client heals
# itself. Quiet-gated so it never interleaves with an active stream.
WS_IDLE_STATUS_TICK_SECS = 5.0     # how often the loop wakes up
WS_IDLE_STATUS_QUIET_SECS = 20.0   # required gap since the last broadcast

# Standard 500 body when the agent pool is unavailable to a REST handler.
# Single source of truth (stacks + jobs routers + api_trigger_job share it).
NO_AGENT_POOL_MSG = 'No agent pool'
_SKILL_SYSTEM_UNAVAILABLE_MSG = 'Skill system unavailable'


def should_push_idle_status(*, now: float, last_broadcast: float, connection_count: int) -> bool:
    """Decide whether the idle-status heartbeat should push a frame now.

    Pure so it is unit-testable without an event loop. ``last_broadcast`` is a
    ``time.monotonic()`` timestamp of the last frame handed to clients (0.0 when
    nothing has been broadcast yet).
    """
    if connection_count <= 0:
        return False
    if last_broadcast <= 0.0:
        # Nothing has been broadcast on this server instance yet. The gate is GLOBAL
        # (broadcast() fans every frame to every client), not per-connection — a fresh
        # client already receives a full `state` frame on accept, so this only guarantees
        # a status frame exists before the first real broadcast. Harmless and self-limiting.
        return True
    return (now - last_broadcast) >= WS_IDLE_STATUS_QUIET_SECS



def _minimal_state(instance_name: Optional[str] = None,
                   max_tokens: int = 8192,
                   default_workspace: Optional[str] = None,
                   api_router_state: Optional[Dict[str, Any]] = None,
                   pool_settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Skeleton state payload for clients when no agent instance is available.

    Shared by build_state()'s "instance not yet created" branch and the /api/state error
    fallback, so the two can never drift on required keys (revisions, pool_settings,
    session/instance name).
    """
    name = instance_name or DEFAULT_SESSION_NAME
    return {
        'messages': [],
        'agent_instances': {},
        'active_stack': [],
        'generating': False,
        'session_name': name,
        'instance_name': name,
        'total_tokens': 0,
        'total_words': 0,
        'max_tokens': max_tokens,
        'summary': '',
        'has_queued_messages': False,
        'queued_messages': [],
        'stopped': False,
        'current_model': 'Unknown',
        'telemetry': None,
        'default_workspace': default_workspace or str(DEFAULT_WORKSPACE),
        'is_waiting': False,
        'api_router': api_router_state or {'endpoints': [], 'agent_priorities': {}},
        'settings_revision': _runtime_state.settings_revision,
        'endpoints_revision': _runtime_state.endpoints_revision,
        'pool_settings': pool_settings if pool_settings is not None else {},
        'agent_classes': [],
    }


# serialize_message imported from agent_cascade.api_integration (unified version)

# ── Logging Setup ─────────────────────────────────────────────────────────────

# ─── App factory ──────────────────────────────────────────────────────────────

def _is_generating(session: dict) -> bool:
    """Check if currently generating (thread-safe)."""
    with session_lock:
        return session.get('generating', False)


def _start_generation(session: dict) -> int:
    """Atomically start generation and return the new generation_id."""
    with session_lock:
        session['stop_requested'] = False
        session['generation_id'] += 1
        session['generating'] = True
        return session['generation_id']


def _stop_generation(session: dict) -> None:
    """Atomically stop generation."""
    with session_lock:
        session['generating'] = False


def _signal_stop(session: dict) -> None:
    """Signal that a stop is requested."""
    with session_lock:
        session['stop_requested'] = True


from agent_cascade.session_caption import (
    read_session_caption as _read_session_caption,
)


def _parse_session_stem(stem: str) -> tuple[str, str, str]:
    """Return (agent_class, instance_name, timestamp) parsed from a session log stem.

    Pure function of the filename stem: a session log is
    <agent_class>_<instance...>_<ts1>_<ts2>.jsonl, so agent_class is the first
    underscore-separated field, timestamp the last two joined, and instance_name the
    remainder. Stems with fewer than 3 fields fall back to ('Unknown', stem, 'Unknown').
    """
    parts = stem.split('_')
    if len(parts) >= 3:
        return parts[0], '_'.join(parts[1:-2]), parts[-2] + '_' + parts[-1]
    return 'Unknown', stem, 'Unknown'


def _scan_sessions_sync(log_dir: Path) -> list[dict]:
    """Synchronous session scan (runs in a worker thread via asyncio.to_thread).

    Manifest-only (BUG_0473/BUG_0476): the listing is built exclusively from the session-file
    manifests under ``<log_dir>/sessions/`` (:func:`_scan_session_files_sync`). Pre-manifest
    legacy ``*.jsonl`` logs are no longer enumerated here — they stay on disk and are opened
    via the load-from-disk feature (BUG_0477). A tree with no manifests (or no ``sessions/``
    dir) lists empty.
    """
    from agent_cascade.session_file import session_files_dir_for_log_dir
    return _scan_session_files_sync(session_files_dir_for_log_dir(log_dir), log_dir)


def _resolve_active_log(sf, log_dir: Path):
    """Resolve a manifest's active log to an existing ``*.jsonl`` on disk, or ``None``.

    When the active log has been rotated away (stale pointer), falls back to the
    most recent sealed chapter log in ``chapter_log_paths`` so the session stays
    listed as loadable (BUG_0529).
    """
    from agent_cascade.session_file import resolve_active_log_path
    resolved = resolve_active_log_path(sf, log_dir)
    if resolved:
        p = Path(resolved)
        if p.is_file():
            return p
    # Fallback: the active log is gone (rotated / aged), but sealed chapter logs
    # may still exist on disk. Return the most recent one.
    for chap in reversed(sf.chapter_log_paths):
        cp = Path(chap) if Path(chap).is_absolute() else Path(log_dir) / chap
        if cp.is_file():
            return cp
    return None


def _is_loadable_jsonl(path: Path, size: int) -> bool:
    """A ``*.jsonl`` log is loadable iff it is non-empty and its first line is valid JSON.

    A zero-byte or first-line-corrupt log is listed but flagged non-loadable. Fail-soft:
    any read or parse error is non-loadable (never raises into the listing).
    """
    if size <= 0:
        return False
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            line1 = f.readline()
    except Exception:
        return False
    if not line1:
        return False
    try:
        json.loads(line1)
    except Exception:
        return False
    return True


def _session_from_manifest(sf, log_dir: Path, manifest_path: Path) -> dict:
    """Build a legacy-shaped session listing entry from a manifest (BUG_0473 P2).

    Identity (agent / instance / display name / timestamp / caption) comes from the manifest —
    the single source of truth — while the referenced active log supplies size/mtime and the
    stale-caption fallback. The dict keys match :func:`_scan_sessions_sync`'s exactly so
    api_list_sessions / the import route / _load_session_history need no shape change. ``path``
    still points at a loadable ``*.jsonl`` because ``load_session_from_log`` is not
    session-file-aware until P3.
    """
    active = _resolve_active_log(sf, log_dir)
    if active is not None:
        st = active.stat(follow_symlinks=False)
        size = st.st_size
        mtime = st.st_mtime
        loadable = _is_loadable_jsonl(active, size)
        # Stale-field fallback (dual-write staleness window until P3+ mints are updated):
        # P0 only writes the caption at creation, so a present-but-stale manifest can have an
        # empty caption while the legacy path would compute one fresh. Never show a blank that
        # the legacy path could have filled — fall back to the content-derived caption.
        caption = sf.caption or _read_session_caption(active, mtime=mtime, size=size)
    else:
        # Referenced log is gone (not yet written / aged away): still list the session (a
        # manifest is a session), but non-loadable, sizing off the manifest's own mtime.
        size = 0
        mtime = manifest_path.stat().st_mtime
        loadable = False
        caption = sf.caption

    session = {
        'path': str(active) if active is not None else str(log_dir / f'{sf.session_id}.jsonl'),
        'name': sf.instance_name,
        'agent': sf.agent_class,
        'timestamp': _parse_session_stem(sf.session_id)[2],   # session_id IS the log stem
        'size': size,
        'mtime': mtime,
        'caption': caption,
        'loadable': loadable,
    }
    if settings.ENABLE_STACK_SWAP:
        display_name = strip_birth_stamp(sf.instance_name)
        session['display_name'] = display_name
        session['instance_name'] = sf.instance_name
        session['name'] = display_name
    return session


def _scan_session_files_sync(sessions_dir: Path, log_dir: Path) -> list[dict]:
    """List sessions from the ``*.session.json`` manifests under ``sessions_dir`` (BUG_0473 P2).

    ``sessions_dir`` is derived from the already-instance-resolved ``log_dir``, so isolation is
    inherited (never hardcoded). Returns ``[]`` when the dir is absent/unreadable or holds no
    readable manifest — with no other fallback, a zero-manifest tree lists empty (BUG_0476:
    manifest-only). A corrupt manifest is skipped (fail-soft, per ``load_session_file``) so one
    bad file never blanks the whole listing.
    """
    if not sessions_dir.exists():
        return []
    from agent_cascade.session_file import iter_root_session_files
    sessions = []
    for manifest_path, sf in iter_root_session_files(sessions_dir):
        try:
            sessions.append(_session_from_manifest(sf, log_dir, manifest_path))
        except Exception as e:
            logger.debug(f"Failed to parse session file info: {e}")
            continue
    # mtime is drawn from two clocks (see _session_from_manifest): the active log's mtime when
    # the manifest resolves to a loadable log, else the manifest file's own mtime.
    sessions.sort(key=lambda x: x['mtime'], reverse=True)
    return sessions


def _ensure_session_file_for_log(log_path: str, log_dir: Path) -> None:
    """Materialize ``sessions/<stem>.session.json`` for a legacy ``*.jsonl`` being loaded.

    Lazy upgrade (BUG_0473 §3.4, now unconditional per BUG_0476): when a legacy log is opened
    or loaded but has no manifest, seed one from its line-1 metadata (``active_log_path`` set
    to the log being loaded — ``str(p)`` — with identity/metadata copied via
    ``SessionFile.from_metadata``) so the next boot-scan lists it via the session-file path.
    Idempotent (skip if the manifest already exists).
    Best-effort: a failure is logged and swallowed — it must never break a session load.
    """
    try:
        from agent_cascade.session_file import (
            SessionFile,
            locked_session_rmw,
            session_file_path,
            session_files_dir_for_log_dir,
            write_session_file,
        )
        p = Path(log_path)
        sessions_dir = session_files_dir_for_log_dir(log_dir)
        if session_file_path(sessions_dir, p.stem).exists():
            return
        with open(p, 'r', encoding='utf-8', errors='replace') as f:
            line1 = f.readline()
        if not line1:
            return
        metadata = json.loads(line1).get('metadata')
        if not isinstance(metadata, dict):
            return
        if metadata.get('parent_instance'):
            return            # subagent log → no manifest (BUG_0478 root-only minting)

        def _rmw():
            # BUG_0483 A7 (§9.5): the check-then-mint is re-verified under the
            # sessions-dir lock, so two concurrent loaders cannot interleave into a
            # duplicate mint, and the write cannot drop a concurrent RMW's fields.
            if session_file_path(sessions_dir, p.stem).exists():
                return        # another loader minted it while we read line-1
            write_session_file(
                SessionFile.from_metadata(session_id=p.stem, metadata=metadata,
                                          active_log_path=str(p)),
                sessions_dir,
            )

        locked_session_rmw(sessions_dir, _rmw)
    except Exception as e:
        logger.debug(f"Lazy session-file upgrade skipped for {log_path}: {e}")


# ── AFK idle auto-reply (server-side; replaces the browser's checkAfkAutoReply) ──

AFK_NUDGE_COOLDOWN = 5 * 60  # seconds — server is now the single source of truth for the AFK nudge cooldown

# AFK_ADMIN_LEASE_TTL: a _afk_admin_nudge in-flight lease self-expires after this long, so a
# force-killed/crashed daemon thread cannot wedge the idle-nudge gate forever.
# Trade-off: the lease is set once at dispatch and never refreshed, so a legit
# Admin review running >TTL can outlive it and allow one stacked dispatch; that
# bounded edge is accepted over a permanent wedge (no heartbeat/refresh added).
AFK_ADMIN_LEASE_TTL = 600.0  # seconds
AFK_NUDGE_TICK_SECS = 5.0    # background re-check cadence for the idle AFK nudge loop
AFK_DEFAULT_MESSAGE = ('User is AFK, continue working on given task or polish/verify '
                       'your work if there are things to improve...')  # server-side default AFK nudge message


def afk_idle_nudge_text(om: OperationManager) -> str:
    """The AFK nudge text, falling back to AFK_DEFAULT_MESSAGE (the original web-UI string)."""
    return (getattr(om, 'afk_message', DEFAULT_AFK_MESSAGE) or '').strip() or AFK_DEFAULT_MESSAGE


# AFK nudge modes: 'basic' (current behavior) and 'admin' (a read-only Admin agent reviews
# the idle session and its output becomes the nudge). Normalization lives in settings.py.
AFK_MODE_BASIC: str = 'basic'
AFK_MODE_ADMIN: str = 'admin'


def afk_nudge_mode(om) -> str:
    """The AFK nudge mode ('basic' | 'admin'), defaulting to basic. Pure, no side effects."""
    return normalize_afk_mode(getattr(om, 'afk_mode', AFK_MODE_DEFAULT))


def afk_should_nudge(pool, om: OperationManager, *, instance_name: str, instance=None,
                     generating: bool, now: float) -> bool:
    """Pure eligibility+cooldown decision for the idle AFK auto-reply. No side effects.

    Returns True exactly once per AFK_NUDGE_COOLDOWN while AFK is on, the agent is idle,
    and no work is queued. The caller performs the send AND the timestamp claim.

    ``instance`` is the resolved pool instance (the caller resolves it via
    ``pool.get_instance(instance_name)``); None means the instance is gone and we must
    not resurrect it.
    """
    if om is None or not getattr(om, 'afk_enabled', DEFAULT_AFK_ENABLED):
        return False
    if generating or getattr(pool, 'stopped', False):
        return False
    if instance is None:
        return False  # instance dismissed mid-run — never resurrect it
    # A RUNNING/SLEEPING (any non-IDLE) instance is not idle — never nudge it. Mirrors
    # should_retrigger_stranded(); only an EXPLICIT non-IDLE state blocks, so doubles that
    # omit .state (which never model fleet state) stay treated as idle.
    from agent_cascade.agent_instance import AgentState
    _state = getattr(instance, 'state', None)
    if _state is not None and _state != AgentState.IDLE:
        return False
    ts = getattr(pool, '_afk_admin_in_flight_ts', 0.0)
    if ts and (now - ts) < AFK_ADMIN_LEASE_TTL:
        return False  # a fresh Admin dispatch lease is active — do not stack dispatches
    if hasattr(pool, 'has_pending') and pool.has_pending(instance_name):
        return False
    if hasattr(pool, 'has_messages') and pool.has_messages(instance_name):
        return False
    last = pool._afk_last_nudge_ts  # initialized explicitly in create_app (never lazy-minted)
    return not last or (now - last) >= AFK_NUDGE_COOLDOWN


def should_retrigger_stranded(*, pool, instance, generating: bool, stop_requested: bool,
                              has_messages: bool) -> bool:
    """Pure decision: does a message stranded at run end need a follow-up run?

    Called from the run-end finally after ``generating`` is cleared. A message still queued
    there arrived after the engine's last drain point; without a follow-up run nothing would
    process it, and ``has_messages`` would block the AFK idle nudge forever.

    ``instance`` is the resolved pool instance (None = dismissed; never resurrect it).
    A non-IDLE instance already has an owner: SLEEPING is handled by the sleep/wake path,
    and ``engine.run()``'s entry guard only accepts IDLE.
    """
    from agent_cascade.agent_instance import AgentState

    if generating or stop_requested or pool is None:
        return False
    if getattr(pool, 'stopped', False):
        return False
    if instance is None:
        return False
    if getattr(instance, 'state', None) != AgentState.IDLE:
        return False
    return bool(has_messages)


def _build_skill_action_table(metrics: dict, hint_loaded_map: Optional[dict] = None) -> list:
    """Build the per-skill hint action-rate table from skill metrics.

    Pure helper (reads only its arguments) so the ordering/exclusion/rounding rules can be
    unit-tested directly, independent of the FastAPI route. Given ``skill_manager.
    get_metrics()`` output it returns
    ``[{skill, hinted, total_loads, agent_selected_loads, hint_loaded, action_rate,
    deliberate_action_rate}]``:

    - EXCLUDES the synthetic ``'self-augmentation'`` entry.
    - ``action_rate = round(total_loads / hinted, 3)`` when ``hinted > 0`` else ``None``.
    - ``deliberate_action_rate = round(agent_selected_loads / hinted, 3)`` when ``hinted > 0``
      else ``None`` (excludes init/advisor auto-loads).
    - Sorted by ``hinted`` descending.
    """
    rows: list = []
    for name, m in (metrics or {}).items():
        if name == 'self-augmentation':
            continue
        m = m or {}
        hints = m.get('hints', 0) or 0
        loads = m.get('total_loads', 0) or 0
        asl = m.get('agent_selected_loads', 0) or 0
        rows.append({
            'skill': name,
            'hinted': hints,
            'total_loads': loads,
            'agent_selected_loads': asl,
            'hint_loaded': (hint_loaded_map or {}).get(str(name).lower(), 0),   # BUG_0617 session-scoped
            'action_rate': round(loads / hints, 3) if hints > 0 else None,
            'deliberate_action_rate': round(asl / hints, 3) if hints > 0 else None,
        })
    rows.sort(key=lambda r: r['hinted'], reverse=True)
    return rows


def _build_skill_evolution_table(metrics: dict) -> list:
    """Per-skill skill-evolution table (read-only projection of the durable ledger).

    Pure helper (reads only its argument) so the ordering/exclusion rules can be
    unit-tested directly, independent of the FastAPI route. Given ``skill_manager.
    get_metrics()`` output it returns ``[{skill, updates, promotions, discards,
    transitions, status}]``:

    - EXCLUDES the synthetic ``'self-augmentation'`` entry.
    - Counts default to 0 when a ledger entry predates these fields (``.get(field, 0)``),
      so an entry with no evolution activity — or an on-disk record written before these fields existed — reads
      as all-zero and never crashes the projection.
    - Sorted by ``transitions`` descending (most-evolved first), name ascending tiebreak.

    Tolerates ``None`` / empty metrics (returns ``[]``).
    """
    rows: list = []
    for name, m in (metrics or {}).items():
        if name == 'self-augmentation':
            continue
        m = m or {}
        rows.append({
            'skill': name,
            'updates': m.get('updates', 0) or 0,
            'promotions': m.get('promotions', 0) or 0,
            'discards': m.get('discards', 0) or 0,
            'aged_out_promotions': m.get('aged_out_promotions', 0) or 0,
            'aged_out_discards': m.get('aged_out_discards', 0) or 0,
            'transitions': m.get('transitions', 0) or 0,
            'status': m.get('status'),
        })
    # transitions desc, then name asc (negate to avoid reverse=True flipping the name key).
    rows.sort(key=lambda r: (-r['transitions'], r['skill']))
    return rows


def _build_skill_evolution_aggregate(table: list, pruned_total: int = 0) -> dict:
    """Global skill-evolution aggregate derived from an evolution table.

    Sums the per-skill fields already projected by :func:`_build_skill_evolution_table`
    (which excludes the synthetic ``'self-augmentation'`` entry), so the aggregate never
    double-counts it. ``acceptance_rate = promoted / (promoted + discarded)`` is the
    Gate-B rating-gate rate (the ticket's headline); it has a divide-by-zero guard →
    ``None`` when no candidate has been decided yet. ``net_inactive`` is net churn
    (skills currently persisted status=inactive); ``pruned_total`` is the durable global
    deletion counter passed in (it lives top-level in the ledger, not per-skill).

    Read-only: mutates nothing. Tolerates an empty ``table`` (returns all-zero / None).
    """
    promotions = sum(r['promotions'] for r in table)
    discards = sum(r['discards'] for r in table)
    decisions = promotions + discards
    return {
        'promotions': promotions,
        'discards': discards,
        'aged_out_promotions': sum(r.get('aged_out_promotions', 0) or 0 for r in table),
        'aged_out_discards': sum(r.get('aged_out_discards', 0) or 0 for r in table),
        'updates': sum(r['updates'] for r in table),
        'net_inactive': sum(1 for r in table if r['status'] == 'inactive'),
        'pruned_total': int(pruned_total or 0),
        'acceptance_rate': round(promotions / decisions, 3) if decisions > 0 else None,
    }


def _empty_skill_evolution_slice() -> dict:
    """Shape-stable empty ``evolution`` slice for /api/telemetry (no pool/metrics/error).

    Guarantees the client always reads a well-shaped ``{aggregate, table}`` — never
    ``undefined`` — so the panel degrades to its empty state instead of NaN-ing.
    """
    return {
        'aggregate': {'promotions': 0, 'discards': 0, 'aged_out_promotions': 0,
                      'aged_out_discards': 0, 'updates': 0, 'net_inactive': 0,
                      'pruned_total': 0, 'acceptance_rate': None},
        'table': [],
    }


# BUG_0528 — compact per-DNA-version telemetry aggregation.
# Pure (no network / no agent state): takes the prompt_hash-labeled records from
# ``dna_cohort.scan_telemetry_with_totals`` and emits one compact row per cohort.
# Read-only: no new telemetry events, no LLM calls — just a group-by + the
# existing gate decisions. ``current_hash`` is the live ``dna.PROMPT_HASH`` so the
# running version is surfaced as APPLIED; every other poolable candidate shows its
# ``run_gate`` status mapped to the compact DRAFT/READY/CUT_CANDIDATE vocabulary.
def _map_dna_gate_status(prompt_hash: str, current_hash: str, decision) -> str | None:
    """Compact gate label for one cohort.

    The live version is APPLIED (it is what is running). A candidate that the gate
    skipped (e.g. the frozen baseline itself) has no decision -> ``None``. Every
    other gate status collapses to the ticket's four-state ladder:
    CUT_CANDIDATE / READY stay verbatim, ACCUMULATING / HOLD -> DRAFT.
    """
    if prompt_hash == current_hash:
        return 'APPLIED'
    if decision is None:
        return None
    status = getattr(decision, 'status', None)
    if status == 'CUT_CANDIDATE':
        return 'CUT_CANDIDATE'
    if status == 'READY':
        return 'READY'
    return 'DRAFT'


def aggregate_dna_summary(records: list, current_hash: str,
                          baseline_hash: str | None = None) -> list:
    """Build the compact ``versions`` list for ``/api/telemetry/dna_summary``.

    ``records`` are the ``prompt_hash``-labeled dicts produced by
    ``dna_cohort.scan_telemetry_with_totals`` (each carrying ``_session_id``).
    Reuses ``count_cohorts`` for session/turn/time-range accounting and
    ``_decide_all`` for gate status, and adds two fields the cohort row does not
    carry: total_tokens (Σ turn_end token estimates) and total_cost (USD).

    ``total_cost`` is an APPROXIMATION: it prices each ``llm_call`` record's
    ``input_tokens_est``/``output_tokens_est`` via ``MODEL_PRICING``. The cached
    subset is not on the event, so cache discounts are not applied — a priced
    upper bound, not the billed figure. It is ``None`` (never a misleading $0)
    when no priced call was seen, mirroring the ``session_cost`` absent-when-zero
    convention. Ghost cohorts (zero LLM calls) are filtered from the view, matching
    the sibling ``get_dna_comparison`` / config table ghost rule.
    """
    from agent_cascade.cost import tokens_to_cost
    from agent_cascade.settings import MODEL_PRICING
    from . import dna_cohort

    def _new_rollup() -> dict:
        """A fresh per-cohort rollup accumulator (single source of the shape)."""
        return {'tokens': 0, 'generated': 0, 'cost': 0.0, 'priced': False, 'root_runs': set()}

    if baseline_hash is None:
        baseline_hash = dna_cohort.DEFAULT_BASELINE_HASH

    cohorts = dna_cohort.count_cohorts(records)
    decisions = dna_cohort._decide_all(cohorts, baseline_hash)

    # Second pass for the two fields the cohort row omits, keyed by prompt_hash.
    rollup: dict[str, dict] = {}
    for r in records:
        ph = r.get('prompt_hash')
        if not ph:
            continue
        g = rollup.setdefault(ph, _new_rollup())
        rtype = r.get('type')
        if rtype == 'turn_end':
            in_tok = int(r.get('input_tokens_est', 0) or 0)
            out_tok = int(r.get('output_tokens_est', 0) or 0)
            g['tokens'] += in_tok + out_tok
            g['generated'] += out_tok
            _f = r.get('_file')
            if _f:
                g['root_runs'].add(_f)
        elif rtype == 'llm_call' and MODEL_PRICING:
            call_cost = tokens_to_cost(
                {
                    'prompt_tokens': r.get('input_tokens_est', 0),
                    'completion_tokens': r.get('output_tokens_est', 0),
                    'cached_tokens': 0,
                },
                MODEL_PRICING.get(r.get('model') or ''),
            )
            if call_cost:
                g['cost'] += call_cost
                g['priced'] = True

    rows: list = []
    for ph, co in cohorts.items():
        if co.ghost:  # zero completed LLM calls — not a usable cohort row.
            continue
        g = rollup.get(ph, _new_rollup())
        tasks = co.tasks
        generated = g['generated']
        root_runs = len(g['root_runs'])
        total_cost = round(g['cost'], 6) if g['priced'] else None
        rows.append({
            'dna_version': co.dna_version_label,
            'prompt_hash': ph,
            'sessions': co.n_sessions,
            'total_turns': tasks,
            'total_tokens': g['tokens'],
            'generated_tokens': generated,
            'total_cost': total_cost,
            'avg_tokens_per_turn': round(g['tokens'] / tasks, 1) if tasks else 0,
            'root_runs': root_runs,
            'avg_generated_tokens_per_root_run': round(generated / root_runs, 1) if root_runs else 0,
            'avg_cost_per_turn': round(g['cost'] / tasks, 6) if (g['priced'] and tasks) else None,
            'gate_status': _map_dna_gate_status(ph, current_hash, decisions.get(ph)),
            'time_range': {'start': co.first_seen, 'end': co.last_seen},
        })
    rows.sort(key=lambda r: (-r['sessions'], r['prompt_hash']))
    return rows


# BUG_0528: tiny in-process cache for /api/telemetry/dna_summary so a UI poll
# every ~30s does not re-run the full telemetry-dir scan. Module-level; read by
# the endpoint inside create_app. Concurrent-poll races are benign (worst case
# two polls both recompute once, last writer wins — the result is idempotent).
_DNA_SUMMARY_TTL = 30.0
_dna_summary_cache = {'ts': 0.0, 'data': None}


def _coerce_timeout_int(raw, label: str):
    """Coerce a timeout value to int, rejecting floats (int() would truncate).

    Accepts an int or a numeric string. Returns ``(parsed_int, None)`` on
    success, or ``(None, JSONResponse-400)`` on failure; ``label`` drives the
    400 message. Shared by the top-level and sdcpp-block timeout checks.

    Module-level and pure: only references the lazily-imported ``JSONResponse``
    and ``int``. ``JSONResponse`` is imported locally here because the
    factory-scoped fastapi import (inside ``create_app``) is not a module global.
    """
    from fastapi.responses import JSONResponse
    if isinstance(raw, float):
        return None, JSONResponse(status_code=400, content={'message': f'{label} must be an integer'})
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, JSONResponse(status_code=400, content={'message': f'{label} must be an integer'})


def _validate_image_gen_config(data: dict) -> tuple:
    """Validate a posted image_gen config body and build the config dict to persist.

    Pure (no factory-local closure): references only module-global timeout
    bounds, ``_coerce_timeout_int``, and a lazily-imported ``JSONResponse``.
    Returns ``(config_dict, None)`` on success, or ``(None, JSONResponse-400)``
    on the first validation failure. The ``@app.post('/api/image_gen')`` route
    parses the body and hands the dict to this function; the file write and
    cache-bust stay in the route (it owns the factory-local config path).

    Type-conditional: for ``type='sdcpp'`` the ``url`` is not required and the
    top-level 30-600s timeout range check is skipped — the ``sdcpp`` block
    carries its own 30-1800s timeout, which is validated here.
    """
    from fastapi.responses import JSONResponse

    gen_type = data.get('type', 'comfyui')
    is_sdcpp = (gen_type == 'sdcpp')

    # Validate URL (must start with http:// or https://). Not required for sdcpp.
    url = data.get('url', '')
    if not is_sdcpp:
        if not isinstance(url, str) or not (url.startswith('http://') or url.startswith('https://')):
            return None, JSONResponse(status_code=400, content={'message': 'url must start with http:// or https://'})

    # Validate top-level timeout. Accept int or numeric string; reject floats
    # (int() would silently truncate e.g. 180.5 → 180). For sdcpp the 30-600s
    # range is skipped — the sdcpp block carries its own 30-1800s timeout.
    timeout, err = _coerce_timeout_int(data.get('timeout', 180), 'timeout')
    if err is not None:
        return None, err
    if not is_sdcpp and not (TIMEOUT_MIN_S <= timeout <= TIMEOUT_MAX_S):
        return None, JSONResponse(status_code=400, content={'message': f'timeout must be between {TIMEOUT_MIN_S} and {TIMEOUT_MAX_S} seconds'})

    config = {
        'type': gen_type,
        'url': url,
        'workflow_dir': data.get('workflow_dir', ''),
        'timeout': timeout,
        'default_workflow': data.get('default_workflow', ''),
    }

    # sdcpp block: pass through + validate. The block is optional — when absent
    # the sdcpp backend is a no-op (see image_gen.py). sdcpp.timeout is
    # validated at 30-1800s, independent of the top-level 30-600s check.
    sdcpp = data.get('sdcpp')
    if sdcpp is not None:
        if not isinstance(sdcpp, dict):
            return None, JSONResponse(status_code=400, content={'message': 'sdcpp block must be a JSON object'})
        sdcpp_cfg = dict(sdcpp)
        sdcpp_timeout = sdcpp_cfg.get('timeout')
        if sdcpp_timeout is not None:
            coerced, err = _coerce_timeout_int(sdcpp_timeout, 'sdcpp.timeout')
            if err is not None:
                return None, err
            sdcpp_cfg['timeout'] = coerced
            if not (TIMEOUT_MIN_S <= sdcpp_cfg['timeout'] <= SDCPP_TIMEOUT_MAX_S):
                return None, JSONResponse(status_code=400, content={'message': f'sdcpp.timeout must be between {TIMEOUT_MIN_S} and {SDCPP_TIMEOUT_MAX_S} seconds'})
        binary = sdcpp_cfg.get('binary')
        if binary is not None and (not isinstance(binary, str) or not binary):
            return None, JSONResponse(status_code=400, content={'message': 'sdcpp.binary must be a non-empty string'})
        config_dir = sdcpp_cfg.get('config_dir')
        if config_dir is not None and (not isinstance(config_dir, str) or not config_dir):
            return None, JSONResponse(status_code=400, content={'message': 'sdcpp.config_dir must be a non-empty string'})
        config['sdcpp'] = sdcpp_cfg

    return config, None


def _merge_media_gen_config(existing: dict, posted: dict) -> dict:
    """Merge-preserve two levels deep and return the merged config to persist.

    The UI posts only the fields it renders, so anything else must survive the
    save — backend blocks the UI has no tab for (e.g. a newly added backend),
    and keys inside a posted block that the UI does not expose (media_types
    ownership lists, backend-only keys). A naive overwrite used to drop exactly
    those.

    Pure (no factory-local closure): only dict/``setdefault``. Mutates ``posted``
    in place and returns it, matching the route's original write target.
    """
    if isinstance(existing, dict):
        for block_key, old_block in existing.items():
            if block_key not in posted:
                posted[block_key] = old_block
            elif isinstance(posted[block_key], dict) and isinstance(old_block, dict):
                for key, value in old_block.items():
                    posted[block_key].setdefault(key, value)
    return posted


def _list_backend_config_stems(section_key: str, default_dir_parts: tuple):
    """List config-file stems for a media_gen backend section.

    Reads the section's ``config_dir`` from the media_gen config, falling back
    to ``default_dir_parts`` (resolved relative to the package parent) when it
    is unset, then returns the stems via ``_list_sdcpp_configs``. Shared by the
    sdcpp and TTS config-listing routes. Pure — lazy tool imports and
    ``Path(__file__)`` (identical at module scope) move with it.
    """
    from agent_cascade.tools.image_gen import _list_sdcpp_configs
    from agent_cascade.tools.media_gen import _get_media_gen_config
    cfg = _get_media_gen_config()
    section = cfg.get(section_key) or {}
    cfg_dir = section.get('config_dir', '') if isinstance(section, dict) else ''
    if not cfg_dir:
        cfg_dir = str(Path(__file__).resolve().parent.parent.joinpath(*default_dir_parts))
    return _list_sdcpp_configs(cfg_dir)


def _resolve_threshold_params(cfg: dict, qp) -> tuple:
    """Resolve k/min_cap/max_cap for the threshold preview.

    Pure helper extracted from ``api_skill_threshold``: config base values,
    optional query-param overrides, then clamps identical to the config
    handlers. Takes ``cfg`` (``agent_pool.llm_cfg`` or ``{}``) and ``qp``
    (``request.query_params``) only — no ``agent_pool`` / ``Request`` /
    ``JSONResponse`` (those stay as closure / ``create_app``-locals).
    Returns ``(k, min_cap, max_cap)``.
    """
    # Base values from the server-side config (same defaults as pool/core.py L238-240).
    try:
        k = float(cfg.get('skill_active_target_k', SKILL_ACTIVE_TARGET_K))
    except (TypeError, ValueError):
        k = SKILL_ACTIVE_TARGET_K
    try:
        min_cap = int(cfg.get('skill_active_min_cap', SKILL_ACTIVE_MIN_CAP))
    except (TypeError, ValueError):
        min_cap = SKILL_ACTIVE_MIN_CAP
    try:
        max_cap = int(cfg.get('skill_active_max_cap', SKILL_ACTIVE_MAX_CAP))
    except (TypeError, ValueError):
        max_cap = SKILL_ACTIVE_MAX_CAP

    # Optional unsaved overrides from the input boxes — parse only if present.
    if 'k' in qp:
        try:
            k = float(qp['k'])
        except (TypeError, ValueError):
            pass
    if 'min_cap' in qp:
        try:
            min_cap = int(qp['min_cap'])
        except (TypeError, ValueError):
            pass
    if 'max_cap' in qp:
        try:
            max_cap = int(qp['max_cap'])
        except (TypeError, ValueError):
            pass

    # Clamp identically to config_handlers so out-of-range input matches a real save+pass.
    k = min(max(0.1, k), 5.0)
    min_cap = min(max(1, min_cap), 200)
    max_cap = min(max(min_cap, max_cap), 1000)
    return k, min_cap, max_cap


def _resolve_score_overrides(cfg: dict, qp) -> dict:
    """Resolve the scoring constants for the threshold preview.

    Pure helper extracted from ``api_skill_threshold``: returns
    ``{kwarg: (value, lo, hi)}`` — base values from ``llm_cfg`` (typed via the
    single source-of-truth ``SKILL_SCORE_SETTINGS`` table), optional query-param
    overrides, each clamped IDENTICALLY to the config handlers. Reads
    module globals ``SKILL_SCORE_SETTINGS`` / ``clamp_skill_setting`` directly;
    the ``_cfg_float`` / ``_cfg_int`` helpers are local to it.
    """
    # Scoring constants: base values from llm_cfg (same keys/defaults as pool/core.py),
    # optional ?q0=&kq=&... overrides for live preview. Each is clamped IDENTICALLY to the
    # config handlers via the single source-of-truth table (settings.SKILL_SCORE_SETTINGS)
    # so a displayed number always matches what a real save+pass would compute. Out-of-range typed
    # values are bounded exactly as they would be after saving.
    def _cfg_float(key: str, default: float) -> float:
        try:
            return float(cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    def _cfg_int(key: str, default: int) -> int:
        try:
            return int(cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    # (llm_cfg key, formula kwarg name) for the 10 scoring settings — single source of truth.
    _score_kwarg_names = {
        'skill_score_q0': 'q0',
        'skill_score_kq': 'kq',
        'skill_score_nhalf': 'nhalf',
        'skill_score_ghalf': 'ghalf',
        'skill_score_rflood': 'rflood',
        'skill_score_tau_turns': 'tau_turns',
        'skill_score_dq': 'dq',
        'skill_score_nmin': 'nmin',
        'skill_fair_window_turns': 'fair_window_turns',
        'skill_max_evictions_per_pass': 'max_evictions_per_pass',
    }
    # Base value from llm_cfg (typed via the table), then clamped to [lo, hi] from the table.
    score_overrides = {}
    for cfg_key, kwarg in _score_kwarg_names.items():
        spec = SKILL_SCORE_SETTINGS[cfg_key]
        val = _cfg_float(cfg_key, spec['default']) if spec['type'] is float else _cfg_int(cfg_key, spec['default'])
        score_overrides[kwarg] = (clamp_skill_setting(cfg_key, val), spec['lo'], spec['hi'])

    # Optional unsaved overrides from the input boxes — parse only if present + parseable.
    for key, (val, lo, hi) in score_overrides.items():
        if key in qp:
            try:
                val = float(qp[key]) if '.' in qp[key] else int(qp[key])
            except (TypeError, ValueError):
                pass  # keep the cfg value on unparseable input
        score_overrides[key] = (min(max(lo, val), hi), lo, hi)
    return score_overrides


def build_skills_router(agent_pool) -> 'APIRouter':
    """Build the skill-invalidation route family as a module-level APIRouter.

    Pure move out of `create_app`. Closes over ONLY its `agent_pool`
    parameter plus module globals (`SKILL_SCORE_SETTINGS`,
    `clamp_skill_setting`). `Request` and `JSONResponse` are
    `create_app` factory-locals, so they are lazily imported here (same
    trap the media_gen config helpers avoid). No `session` /
    `api_sessions` / event-loop / send-queue / `broadcast` closure.

    Routes (behavior-identical to the removed inline definitions):
      GET  /api/skills             list skills + active/inactive status
      GET  /api/skills/threshold   read-only rebalance-threshold preview
      POST /api/skills/toggle      toggle one skill's status
      POST /api/skills/migrate     (re)run schema-1.3 metrics migration
    """
    from fastapi import APIRouter, Request
    from fastapi.responses import JSONResponse

    router = APIRouter()

    @router.get('/api/skills')
    async def api_list_skills():
        """List all skills with their active/inactive status (schema 1.3)."""
        sm = getattr(agent_pool, 'skill_manager', None) if agent_pool else None
        if not sm:
            return JSONResponse(status_code=503, content={'message': _SKILL_SYSTEM_UNAVAILABLE_MSG})
        return {'skills': sm.list_skills_with_status()}

    @router.get('/api/skills/threshold')
    async def api_skill_threshold(request: Request):
        """READ-ONLY preview of the current rebalance threshold. No apply/mutation.

        Reads k/min_cap/max_cap from ``agent_pool.llm_cfg`` (same keys/defaults as pool/core.py),
        but accepts optional ``?k=&min_cap=&max_cap=`` overrides so the UI can preview live as the
        user types. Overrides are clamped EXACTLY like the config handlers (k→[0.1,5],
        min_cap→[1,200], max_cap→[min_cap,1000]) so a displayed number always matches what a real
        save+pass would compute. Returns the preview dict directly (200) or 503 if no skill_manager.
        """
        sm = getattr(agent_pool, 'skill_manager', None) if agent_pool else None
        if not sm:
            return JSONResponse(status_code=503, content={'message': _SKILL_SYSTEM_UNAVAILABLE_MSG})
        cfg = (agent_pool.llm_cfg or {}) if hasattr(agent_pool, 'llm_cfg') else {}
        qp = request.query_params

        k, min_cap, max_cap = _resolve_threshold_params(cfg, qp)
        score_overrides = _resolve_score_overrides(cfg, qp)

        return sm.compute_rebalance_preview(
            k=k, min_cap=min_cap, max_cap=max_cap,
            q0=score_overrides['q0'][0], kq=score_overrides['kq'][0],
            n_half=score_overrides['nhalf'][0], g_half=score_overrides['ghalf'][0],
            r_floor=score_overrides['rflood'][0], tau_turns=score_overrides['tau_turns'][0],
            dq=score_overrides['dq'][0], n_min=score_overrides['nmin'][0],
            fair_window_turns=score_overrides['fair_window_turns'][0],
            max_evictions_per_pass=score_overrides['max_evictions_per_pass'][0])

    @router.post('/api/skills/toggle')
    async def api_toggle_skill(data: dict):
        """Toggle one skill's status. Body: {"name": str, "status": "active"|"inactive"}."""
        sm = getattr(agent_pool, 'skill_manager', None) if agent_pool else None
        if not sm:
            return JSONResponse(status_code=503, content={'message': _SKILL_SYSTEM_UNAVAILABLE_MSG})
        name = (data or {}).get('name')
        status = (data or {}).get('status')          # "active" | "inactive"
        if not name or status not in ('active', 'inactive'):
            return JSONResponse(status_code=400, content={'message': "'name' and 'status' (active|inactive) required"})
        ok, msg = sm.enable_skill(name) if status == 'active' else sm.disable_skill(name)
        code = 200 if ok else 404
        return JSONResponse(status_code=code, content={'ok': ok, 'name': name, 'status': status if ok else None, 'message': msg})

    @router.post('/api/skills/migrate')
    async def api_migrate_skills():
        """Manually (re)run the one-time metrics migration to schema 1.3 (idempotent)."""
        sm = getattr(agent_pool, 'skill_manager', None) if agent_pool else None
        if not sm:
            return JSONResponse(status_code=503, content={'message': _SKILL_SYSTEM_UNAVAILABLE_MSG})
        try:
            sm._migrate_metrics_to_v13()
            return {'ok': True, 'message': 'metrics migrated to schema 1.3 (idempotent)'}
        except Exception as e:  # noqa: BLE001
            return JSONResponse(status_code=500, content={'ok': False, 'message': str(e)})
    return router


def build_stacks_router(agent_pool) -> 'APIRouter':
    """Build the ``/api/stacks`` fleet-snapshot & stack-swap route family.

    Mirrors :func:`build_skills_router`: an ``APIRouter`` closing over only its
    ``agent_pool`` parameter, with FastAPI bits lazily imported (they are
    ``create_app`` factory-locals). ALL routes are gated on
    ``settings.ENABLE_STACK_SWAP`` — when off they return 501 Not Implemented (M1).
    The swap/capture/list/delete logic lives in :mod:`agent_cascade.snapshot` so the
    REST, WS and Telegram surfaces never drift.

    Routes:
      GET    /api/stacks                      list active + parked stacks/snapshots
      POST   /api/stacks/swap                 { "target_stack_id": str } -> swap_stack
      POST   /api/stacks/{stack_id}/snapshot   capture a non-destructive snapshot
      POST   /api/stacks/{stack_id}/rollback   restore control-plane state from a saved snapshot (no KV)
      DELETE /api/stacks/{stack_id}            delete a parked stack (409 if active)
    """
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse

    router = APIRouter()

    def _off() -> 'JSONResponse':
        return JSONResponse(status_code=501,
                            content={'message': 'stack swap disabled (set ENABLE_STACK_SWAP=true)'})

    def _guard() -> 'JSONResponse | None':
        """Not-implemented when swap is off; 500 when no pool; None when both pass."""
        if not settings.ENABLE_STACK_SWAP:
            return _off()
        if agent_pool is None:
            return JSONResponse(status_code=500, content={'message': NO_AGENT_POOL_MSG})
        return None

    @router.get('/api/stacks')
    async def api_list_stacks():
        fail = _guard()
        if fail is not None:
            return fail
        from agent_cascade import snapshot
        return await asyncio.to_thread(snapshot.list_stacks, agent_pool)

    @router.post('/api/stacks/swap')
    async def api_swap_stack(data: dict):
        """Atomically park the active stack and activate the requested target.

        Body: ``{ "target_stack_id": str, "target_snapshot_id"?: str }``. Blocking (it parks + restores), so it
        runs on a worker thread via ``asyncio.to_thread`` to avoid stalling the loop.
        ``ValueError`` (no such snapshot) -> 400; ``SnapshotIntegrityError`` (bad
        target log / stack mismatch) -> 422.
        """
        fail = _guard()
        if fail is not None:
            return fail
        target = (data or {}).get('target_stack_id')
        target_snapshot_id = (data or {}).get('target_snapshot_id')
        if not target or not isinstance(target, str):
            return JSONResponse(status_code=400,
                                content={'message': "'target_stack_id' (str) required"})
        from agent_cascade.snapshot import SnapshotIntegrityError, swap_stack
        try:
            await asyncio.to_thread(swap_stack, agent_pool, target,
                                    target_snapshot_id=target_snapshot_id)
        except SnapshotIntegrityError as e:
            return JSONResponse(status_code=422, content={'message': str(e)})
        except ValueError as e:
            return JSONResponse(status_code=400, content={'message': str(e)})
        except Exception as e:  # noqa: BLE001 — surface activation errors without leaking a 500 traceback body
            logger.exception('[STACK_SWAP] REST swap to %r failed', target)
            return JSONResponse(status_code=500, content={'message': f'swap failed: {e}'})
        from agent_cascade.session_state_store import load_active_stack_id
        return {'status': 'ok', 'active_stack_id': load_active_stack_id() or None}

    @router.post('/api/stacks/{stack_id}/snapshot')
    async def api_snapshot_stack(stack_id: str):
        fail = _guard()
        if fail is not None:
            return fail
        from agent_cascade import snapshot
        res = await asyncio.to_thread(snapshot.snapshot_stack, agent_pool, stack_id)
        if res is None:
            return JSONResponse(status_code=409, content={'message': 'no live fleet to snapshot'})
        return res

    @router.delete('/api/stacks/{stack_id}')
    async def api_delete_stack(stack_id: str):
        """Delete a parked stack and its snapshot files. KV is left untouched (409 for the active stack)."""
        fail = _guard()
        if fail is not None:
            return fail
        from agent_cascade.snapshot import ActiveStackDeletionError, delete_stack
        try:
            return await asyncio.to_thread(delete_stack, agent_pool, stack_id)
        except ActiveStackDeletionError as e:
            return JSONResponse(status_code=409, content={'message': str(e)})
        except Exception as e:  # noqa: BLE001
            logger.exception('[STACK_OPS] REST delete of stack %r failed', stack_id)
            return JSONResponse(status_code=500, content={'message': f'delete failed: {e}'})

    @router.delete('/api/stacks/{stack_id}/snapshots/{snapshot_id}')
    async def api_delete_snapshot(stack_id: str, snapshot_id: str):
        """Delete one saved session snapshot."""
        fail = _guard()
        if fail is not None:
            return fail
        from agent_cascade.snapshot import delete_snapshot
        try:
            return await asyncio.to_thread(delete_snapshot, agent_pool, stack_id, snapshot_id)
        except ValueError as e:
            return JSONResponse(status_code=404, content={'message': str(e)})
        except Exception as e:  # noqa: BLE001
            logger.exception('[STACK_OPS] REST delete snapshot %r of stack %r failed', snapshot_id, stack_id)
            return JSONResponse(status_code=500, content={'message': f'delete failed: {e}'})

    @router.post('/api/stacks/{stack_id}/rollback')
    async def api_rollback_stack(stack_id: str, data: dict | None = None):
        """Roll the fleet back to a previous snapshot (control-plane only, never restores KV).

        Body: ``{ "index"?: int }`` — indexes the stack's write-ordered snapshot ring
        buffer (newest last), ``-1`` = newest (default), ``0`` = oldest reachable.
        Blocking (rehydrates the fleet), so it runs on a worker thread. ``ValueError``
        (unknown stack / out-of-range index) -> 400; ``SnapshotIntegrityError`` (target
        not safely restorable, e.g. collides with live instances of the active stack) -> 422.
        """
        fail = _guard()
        if fail is not None:
            return fail
        index = (data or {}).get('index', -1)
        if not isinstance(index, int):
            return JSONResponse(status_code=400,
                                content={'message': "'index' must be an integer (default -1)"})
        from agent_cascade.snapshot import SnapshotIntegrityError, rollback_to_snapshot
        try:
            return await asyncio.to_thread(rollback_to_snapshot, agent_pool, stack_id, index=index)
        except ValueError as e:
            return JSONResponse(status_code=400, content={'message': str(e)})
        except SnapshotIntegrityError as e:
            return JSONResponse(status_code=422, content={'message': str(e)})
        except Exception as e:  # noqa: BLE001 — surface restore errors without a 500 traceback body
            logger.exception('[STACK_OPS] REST rollback of stack %r failed', stack_id)
            return JSONResponse(status_code=500, content={'message': f'rollback failed: {e}'})

    return router


def build_jobs_router(agent_pool, send_queue_getter=None) -> 'APIRouter':
    """Build the ``/api/jobs`` event-job route family.

    Mirrors :func:`build_stacks_router`: an ``APIRouter`` closing over only its
    ``agent_pool`` parameter, with FastAPI bits lazily imported and the job logic
    living in :mod:`agent_cascade.job_driver` / :mod:`agent_cascade.job_registry` so
    the REST, WS and Telegram surfaces never drift. Defining a job swaps nothing — a job
    definition is just a registry record — so ``POST /api/jobs`` (upsert) and
    ``GET /api/jobs`` (a read-only list) are **pool-only**: they gate only on a live pool
    via ``_pool_guard()`` and work with ``ENABLE_STACK_SWAP`` off. Only *firing* a
    park-path job swaps the live stack, so ``POST /api/jobs/trigger`` for a non-built-in
    job stays swap-gated (501 Not Implemented when swap is off; the built-in ``quick``
    job runs on the parent-less SOLO driver and is always accepted). The schedule CRUD
    family below is likewise swap-independent — schedules are inert persisted records a
    timer thread acts on — so those routes gate only on a live pool via ``_pool_guard()``
    (the only remaining swap gate in this family is ``api_trigger_job``'s park-path branch).

    Routes:
      POST /api/jobs           register/update a job definition (upsert) [pool-only:
                               writes the registry only, never parks/swaps the stack]
      GET  /api/jobs           list all job definitions (read-only) [pool-only]
      POST /api/jobs/trigger   { "job_id": str, "payload": any, "effort"?: str } -> queue a run
                               202 stacked / 404 unknown-or-disabled / 503 stack full
                               [park-path jobs swap-gated: 501 without ENABLE_STACK_SWAP;
                               the built-in ``quick`` job runs SOLO and is always accepted]
      GET    /api/jobs/schedule            list all schedules (pool-only)
      POST   /api/jobs/schedule            full-replacement upsert (pool-only)
      DELETE /api/jobs/schedule/{job_id}   remove a schedule (pool-only)
    """
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse

    router = APIRouter()

    def _off() -> 'JSONResponse':
        return JSONResponse(status_code=501,
                            content={'message': 'event jobs disabled (set ENABLE_STACK_SWAP=true)'})

    def _pool_guard() -> 'JSONResponse | None':
        """500 when no pool; None otherwise (swap-independent routes: job registry
        upsert / read-only list / schedule CRUD — defining or editing records never
        fires, parks or swaps the live stack; *firing* a park-path job is the
        swap-gated part, and lives in ``api_trigger_job``)."""
        if agent_pool is None:
            return JSONResponse(status_code=500, content={'message': NO_AGENT_POOL_MSG})
        return None

    def _bad_effort(effort) -> bool:
        """Shared validation for trigger and schedule effort values."""
        return effort is not None and (
            not isinstance(effort, str)
            or effort.strip().lower() not in settings.EFFORT_LEVELS
        )

    def _known_agent_classes() -> list:
        """Registered agent-class template names (verbatim, case-preserved).

        ``pool.list_agents()`` is the single source of truth for valid classes; the
        soul-file lookup and the template registry both key on these exact strings, so
        callers must never lower-case them. Returns ``[]`` when the pool exposes no
        listing (broken pool double / listing fault) — that FAILS CLOSED, so an explicit
        agent_class is rejected rather than silently accepted.
        """
        try:
            return sorted(agent_pool.list_agents())
        except Exception:
            logger.exception('[JOBS] list_agents failed; agent_class validation fails closed')
            return []

    def _bad_agent_class(agent_class) -> bool:
        """Shared validation for job-def and schedule ``agent_class`` values.

        ``None`` (omitted) is NOT invalid — it means "fall back to the backend
        default". Any other present value must be a non-empty string naming a
        registered class, matched case-sensitively (``'Orchestrator'`` is rejected
        when only ``'orchestrator'`` exists).
        """
        if agent_class is None:
            return False
        if not isinstance(agent_class, str) or not agent_class.strip():
            return True
        return agent_class.strip() not in _known_agent_classes()

    def _agent_class_msg() -> str:
        """Human-readable 400 message naming the accepted classes."""
        known = _known_agent_classes()
        options = 'one of ' + '|'.join(known) if known else '(none registered — none accepted)'
        return f"'agent_class' must be a registered agent class {options} or be omitted"

    @router.post('/api/jobs')
    async def api_upsert_job(data: dict):
        """Register or replace a job definition. Body is the job_def dict (``job_id`` required).

        Pool-only: writing a job definition touches only the registry and never parks or
        swaps the live stack, so it works with ``ENABLE_STACK_SWAP`` off (firing a job is
        the swap-gated part, and lives in ``api_trigger_job``)."""
        fail = _pool_guard()
        if fail is not None:
            return fail
        if _bad_agent_class((data or {}).get('agent_class')):
            return JSONResponse(status_code=400, content={'message': _agent_class_msg()})
        from agent_cascade.job_registry import _ensure_job_registry
        try:
            stored = await asyncio.to_thread(
                lambda: _ensure_job_registry(agent_pool).upsert(data or {}))
        except Exception as e:  # noqa: BLE001 — clean JSON body instead of a raw 500 traceback
            logger.exception('[JOBS] REST upsert failed')
            return JSONResponse(status_code=500, content={'message': f'upsert failed: {e}'})
        if stored is None:
            return JSONResponse(status_code=400, content={'message': "'job_id' (str) required"})
        return {'status': 'ok', 'job': stored}

    @router.get('/api/jobs')
    async def api_list_jobs():
        """List all registered job definitions (read-only, pool-only)."""
        fail = _pool_guard()
        if fail is not None:
            return fail
        from agent_cascade.job_registry import _ensure_job_registry
        try:
            return await asyncio.to_thread(lambda: _ensure_job_registry(agent_pool).all())
        except Exception as e:  # noqa: BLE001 — clean JSON body instead of a raw 500 traceback
            logger.exception('[JOBS] REST list failed')
            return JSONResponse(status_code=500, content={'message': f'list failed: {e}'})

    @router.post('/api/jobs/trigger')
    async def api_trigger_job(data: dict):
        """Queue an event job. Body: ``{ "job_id": str, "payload": any, "ui_cfg"?: dict, "effort"?: str }``.

        Non-blocking — it validates and stacks the trigger, returning immediately;
        the run happens on the pool's serial worker thread. ``JobNotFound`` (unknown or
        disabled id) -> 404; ``JobStackFull`` -> 503; otherwise 202 Accepted (stacked).
        ``effort`` is an optional per-trigger notch override (low/medium/high/ultra);
        when omitted the job's own configured effort is used.

        The built-in ``quick`` job runs on the parent-less SOLO driver (no park/swap),
        so it is accepted regardless of ``ENABLE_STACK_SWAP``; any other (park-path) job
        still requires swap on and answers 501 when it is off.
        """
        if agent_pool is None:
            return JSONResponse(status_code=500, content={'message': NO_AGENT_POOL_MSG})
        body = data or {}
        job_id = body.get('job_id')
        if not job_id or not isinstance(job_id, str):
            return JSONResponse(status_code=400, content={'message': "'job_id' (str) required"})
        effort = body.get('effort')
        if _bad_effort(effort):
            return JSONResponse(status_code=400, content={
                'message': f"'effort' must be one of {'|'.join(settings.EFFORT_LEVELS)}"})
        from agent_cascade.job_driver import JobNotFound, JobStackFull
        from agent_cascade.job_registry import BUILTIN_QUICK_JOB_ID
        trigger_kwargs = {}
        if job_id == BUILTIN_QUICK_JOB_ID:
            from agent_cascade.quickjob_solo import trigger_solo_quick as _dispatch
            # BUG_0482: wire the loop-bound send_queue + running loop into the SOLO-quick
            # dispatch only, so run_solo_job's finally can push a post-resume status frame
            # clearing stale is_halted on the halted endpoint competitors. The park-path
            # (non-solo) job stays headless over REST — streaming it here would be an
            # out-of-scope behavior change.
            if send_queue_getter is not None:
                loop = asyncio.get_running_loop()
                trigger_kwargs['send_queue'] = send_queue_getter(loop)
                trigger_kwargs['loop'] = loop
        else:
            if not settings.ENABLE_STACK_SWAP:
                return _off()
            from agent_cascade.job_driver import trigger_job as _dispatch
        try:
            depth = await asyncio.to_thread(
                _dispatch, agent_pool, job_id, body.get('payload'), body.get('ui_cfg'),
                effort=effort, **trigger_kwargs)
        except JobNotFound as e:
            return JSONResponse(status_code=404, content={'message': str(e)})
        except JobStackFull as e:
            return JSONResponse(status_code=503, content={'message': str(e)})
        except Exception as e:  # noqa: BLE001 — surface trigger errors without a 500 traceback body
            logger.exception('[JOBS] REST trigger of %r failed', job_id)
            return JSONResponse(status_code=500, content={'message': f'trigger failed: {e}'})
        return JSONResponse(status_code=202, content={'status': 'queued', 'job_id': job_id, 'stack_depth': depth})

    # -- Schedule CRUD (BUG_0659) — swap-independent, pool-only ---------------
    # These routes edit persisted schedule records; the tick loop is the sole
    # firing path. Editing a schedule parks or swaps nothing, so — like the job
    # upsert / list routes above — they gate on a live pool and nothing else, and
    # never touch ENABLE_STACK_SWAP. They DO keep
    # the scheduler's runtime presence in sync with the store: writing an enabled
    # schedule starts the tick loop (no boot flag needed), and removing or
    # disabling the last enabled one stops it. That sync is best-effort and never
    # fails the write.  (``_pool_guard`` is defined above, beside ``_off``.)

    @router.get('/api/jobs/schedule')
    async def api_list_schedules():
        """List all stored schedules as ``job_id -> schedule`` (raw epoch fields)."""
        fail = _pool_guard()
        if fail is not None:
            return fail
        from agent_cascade.job_scheduler import _ensure_schedule_store
        try:
            return await asyncio.to_thread(lambda: _ensure_schedule_store(agent_pool).all())
        except Exception as e:  # noqa: BLE001 — clean JSON body instead of a raw 500 traceback
            logger.exception('[SCHED] REST list failed')
            return JSONResponse(status_code=500, content={'message': f'schedule list failed: {e}'})

    @router.post('/api/jobs/schedule')
    async def api_upsert_schedule(data: dict):
        """Create or replace a schedule (full-replacement semantics).

        Body: ``{ "job_id": str, "schedule": { "type": "cron|interval|once", ... } }``.
        The whole schedule object must be resent on every edit (no merge), so
        enable/disable means flipping ``enabled``, and re-enabling an exhausted
        ``once`` requires a NEW future ``run_at`` — posting the whole record back.
        ``schedule.effort`` is optional; when present it must name a valid level
        (same guard as ``api_trigger_job``) and is stored lower-cased.
        ``schedule.agent_class`` is optional; when present it must name a registered
        agent class (case-sensitive, matched against ``pool.list_agents()``) and is
        stored verbatim — omitting it falls back to the backend quick-job default.

        ``next_fire_at`` is computed by ``normalize_new_schedule`` so a freshly
        created schedule is visible to the tick loop. Status codes: 400 missing /
        invalid ``job_id`` / ``schedule`` / ``effort``, or a schedule with no valid
        future fire (nothing stored); 404 unknown-or-disabled ``job_id``; on success
        200 with the stored record echoing ``next_fire_at``.
        """
        fail = _pool_guard()
        if fail is not None:
            return fail
        body = data or {}
        job_id = body.get('job_id')
        if not isinstance(job_id, str) or not job_id.strip():
            return JSONResponse(status_code=400, content={'message': "'job_id' (str) required"})
        job_id = job_id.strip()
        schedule = body.get('schedule')
        if not isinstance(schedule, dict):
            return JSONResponse(status_code=400, content={'message': "'schedule' (dict) required"})
        effort = schedule.get('effort')
        if _bad_effort(effort):
            return JSONResponse(status_code=400, content={
                'message': f"'effort' must be one of {'|'.join(settings.EFFORT_LEVELS)}"})
        if effort is not None:
            schedule['effort'] = effort.strip().lower()
        # agent_class mirrors effort but is NEVER lower-cased: the soul-file lookup and
        # the template registry key on the exact name. Omitted/None is valid (falls back
        # to the backend default); any present value must name a registered class.
        agent_class = schedule.get('agent_class')
        if _bad_agent_class(agent_class):
            return JSONResponse(status_code=400, content={'message': _agent_class_msg()})
        if agent_class is not None:
            schedule['agent_class'] = agent_class.strip()
        # Registry check mirrors trigger_solo_quick: unknown/disabled job -> 404.
        from agent_cascade.job_registry import _ensure_job_registry
        try:
            job_def = await asyncio.to_thread(
                lambda: _ensure_job_registry(agent_pool).get(job_id))
        except Exception as e:  # noqa: BLE001 — clean JSON body instead of a raw 500 traceback
            logger.exception('[SCHED] REST upsert registry check failed')
            return JSONResponse(status_code=500, content={'message': f'schedule upsert failed: {e}'})
        if job_def is None or not job_def.get('enabled', True):
            return JSONResponse(status_code=404,
                                content={'message': f"job {job_id!r} not found or disabled"})
        # No future fire (unknown/malformed type, inert interval, past once) -> 400, not stored.
        from agent_cascade.job_scheduler import normalize_new_schedule
        normalized = normalize_new_schedule(schedule, now=time.time())
        if normalized is None:
            stype = schedule.get('type')
            return JSONResponse(status_code=400, content={
                'message': f"schedule for {job_id!r} has no valid future fire "
                           f"(unknown type / inert interval / malformed cron / past run_at); "
                           f"got type={stype!r}"})
        from agent_cascade.job_scheduler import _ensure_schedule_store
        try:
            stored = await asyncio.to_thread(
                lambda: _ensure_schedule_store(agent_pool).upsert(job_id, normalized))
        except Exception as e:  # noqa: BLE001 — clean JSON body instead of a raw 500 traceback
            logger.exception('[SCHED] REST upsert failed')
            return JSONResponse(status_code=500, content={'message': f'schedule upsert failed: {e}'})
        if stored is None:
            return JSONResponse(status_code=400, content={'message': "'job_id' (str) required"})
        # Jobs imply the scheduler: an enabled record (or one that leaves another
        # enabled behind) starts the tick loop, and disabling the last enabled one
        # stops it. Best-effort and never fails the write (see helper docstring).
        from agent_cascade.job_scheduler import apply_scheduler_runtime_state
        apply_scheduler_runtime_state(agent_pool)
        return {'status': 'ok', 'job_id': job_id, 'schedule': stored}

    @router.delete('/api/jobs/schedule/{job_id}')
    async def api_delete_schedule(job_id: str):
        """Remove ``job_id``'s schedule. 200 when it existed, 404 when it did not."""
        fail = _pool_guard()
        if fail is not None:
            return fail
        if not isinstance(job_id, str) or not job_id.strip():
            return JSONResponse(status_code=400, content={'message': "'job_id' (str) required"})
        job_id = job_id.strip()
        from agent_cascade.job_scheduler import _ensure_schedule_store
        try:
            existed = await asyncio.to_thread(
                lambda: _ensure_schedule_store(agent_pool).remove(job_id))
        except Exception as e:  # noqa: BLE001 — clean JSON body instead of a raw 500 traceback
            logger.exception('[SCHED] REST delete failed')
            return JSONResponse(status_code=500, content={'message': f'schedule delete failed: {e}'})
        if not existed:
            return JSONResponse(status_code=404, content={'message': f'no schedule for {job_id}'})
        # Removing the last enabled schedule stops the tick loop; other enabled
        # schedules keep it running. Best-effort, never fails the delete.
        from agent_cascade.job_scheduler import apply_scheduler_runtime_state
        apply_scheduler_runtime_state(agent_pool)
        return {'status': 'removed', 'job_id': job_id, 'existed': True}

    return router


def build_media_gen_router() -> 'APIRouter':
    """Build the media_gen config route family as a module-level APIRouter.

    Depends on module-level `_merge_media_gen_config` /
    `_list_backend_config_stems` plus the shared media_gen store
    (`agent_cascade.media_gen_config`, which persists the settings inside
    `pool_settings.json`). `Request` and `JSONResponse` are `create_app`
    factory-locals, so they are lazily imported. No `session` / `agent_pool` /
    event-loop / send-queue / `broadcast` closure.

    Routes:
      GET  /api/media_gen                  settings + read-only project_root
      POST /api/media_gen                  save settings (merge-preserve)
      GET  /api/media_gen/manifest         data-driven backend manifest
      GET  /api/media_gen/workflows        ComfyUI workflow stems by media type
      GET  /api/media_gen/sdcpp_configs    sdcpp per-model config stems
      GET  /api/media_gen/tts_configs      TTS voice-config stems
    """
    from fastapi import APIRouter, Request
    from fastapi.responses import JSONResponse

    router = APIRouter()

    @router.get('/api/media_gen')
    async def get_media_gen_config():
        """Return the current media_gen settings (full object).

        Adds a read-only ``project_root`` key (the AgentCascade install dir, NOT the
        agent workspace — the two are different directories on a normal install). The
        UI seeds its workflow_dir / sdcpp config_dir / TTS config_dir fallbacks from
        this so a fresh install is portable instead of hardcoding one machine's layout.
        The key is stripped on POST so it can never be persisted into the settings file.
        """
        from agent_cascade.tools.media_gen import _get_media_gen_config
        cfg = dict(_get_media_gen_config())
        # project_root is the AC install dir, computed independently of where
        # the settings file lives (the config dir may be relocated via
        # AGENT_CASCADE_CONFIG_DIR, so deriving it from the config path would go stale).
        cfg['project_root'] = str(Path(__file__).resolve().parent.parent)
        return cfg

    @router.post('/api/media_gen')
    async def save_media_gen_config(request: Request):
        """Save media_gen settings into the shared pool_settings.json store.

        Merge-preserves fields the UI does not render, then busts the config cache
        so the running tool picks the new values up immediately.
        """
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={'message': 'Invalid JSON body'})

        if not isinstance(data, dict):
            return JSONResponse(status_code=400, content={'message': 'Body must be a JSON object'})

        # project_root is a read-only view field (see GET above); never persist it.
        data.pop('project_root', None)

        # Each backend block must be an object; a non-dict would break the tool's
        # .get() calls at load time. Validation set is the data-driven manifest,
        # so a newly registered backend validates without touching this file.
        from agent_cascade import media_gen_config
        error = media_gen_config.validate_media_gen_config(data)
        if error:
            return JSONResponse(status_code=400, content={'message': error})

        try:
            # Merge-preserve so fields the UI does not render survive the save
            # (see the pure module-level _merge_media_gen_config). The store save
            # busts the settings cache, so the tool sees the merge immediately.
            existing = media_gen_config.get_media_gen_config()
            merged = _merge_media_gen_config(existing, data)
            media_gen_config.save_media_gen_config(merged)
        except OSError as e:
            return JSONResponse(status_code=500, content={'message': f"Failed to write config: {e}"})

        return {'status': 'ok'}

    @router.get('/api/media_gen/manifest')
    async def get_media_gen_manifest():
        """Data-driven backend manifest for the UI: ids, labels, field specs, defaults.

        Composed in ``media_backends/__init__`` from each backend class's declared
        ``manifest`` — the UI builds its backend tabs and field controls from this
        instead of hardcoded per-backend markup, so adding a backend needs no UI edit.
        """
        from agent_cascade.tools.media_backends import BACKEND_MANIFEST
        return {'backends': BACKEND_MANIFEST}

    @router.get('/api/media_gen/workflows')
    async def list_media_gen_workflows():
        """List ComfyUI workflow stems grouped by media type ({image,video,audio}).

        The grouping is the config's declared ownership (the same reverse index the
        AUTO resolver uses), so the UI pulldown stays in lockstep with resolve_backend.
        """
        from agent_cascade.tools.media_gen import _get_media_gen_config
        cfg = _get_media_gen_config()
        block = cfg.get('comfyui') or {}
        media_types = block.get('media_types') if isinstance(block, dict) else None
        grouped = {'image': [], 'video': [], 'audio': []}
        if isinstance(media_types, dict):
            for mtype in ('image', 'video', 'audio'):
                names = media_types.get(mtype)
                if isinstance(names, list):
                    grouped[mtype] = [n for n in names if isinstance(n, str)]
        return grouped

    @router.get('/api/media_gen/sdcpp_configs')
    async def list_media_gen_sdcpp_configs():
        """List sdcpp per-model config stems (mirrors /api/image_gen/sdcpp_configs)."""
        return _list_backend_config_stems('sdcpp', ('config', 'sdcpp'))

    @router.get('/api/media_gen/tts_configs')
    async def list_media_gen_tts_configs():
        """List TTS voice-config stems (kokoro_default, outetts_default, ...)."""
        return _list_backend_config_stems('kobold_tts', ('config', 'media_gen', 'tts'))

    return router


def build_image_gen_router() -> 'APIRouter':
    """Build the image_gen config route family as a module-level APIRouter.

    Pure move out of `create_app`. Depends only on module globals
    (`_validate_image_gen_config`, `atomic_write_json`, plus `Path`/`logger`);
    the `_image_gen_config_path` factory-local is recomputed here (same
    expression — `__file__` is this same module). `Request` and `JSONResponse`
    are `create_app` factory-locals, so they are lazily imported. No `session`
    / `agent_pool` / event-loop / send-queue / `broadcast` closure.

    Routes (behavior-identical to the removed inline definitions):
      GET  /api/image_gen                  current image gen config
      POST /api/image_gen                  save image gen config (validated)
      GET  /api/image_gen/workflows        available workflow files
      GET  /api/image_gen/sdcpp_configs    available sdcpp model config files
    """
    from fastapi import APIRouter, Request
    from fastapi.responses import JSONResponse

    router = APIRouter()

    # Config lives at <AgentCascade_root>/config/image_gen.json. api_server.py is
    # inside agent_cascade/, so the project root is one level up (parent.parent).
    _image_gen_config_path = Path(__file__).resolve().parent.parent / 'config' / 'image_gen.json'

    @router.get('/api/image_gen')
    async def get_image_gen_config():
        """Return current image gen config."""
        from agent_cascade.tools.image_gen import _get_image_gen_config
        return _get_image_gen_config()

    @router.post('/api/image_gen')
    async def save_image_gen_config(request: Request):
        """Save image gen config.

        URL format, top-level timeout range, and any sdcpp-block timeout are
        validated by ``_validate_image_gen_config``; this route only parses the
        body and delegates to that helper.
        """
        try:
            data = await request.json()
        except Exception:
            return JSONResponse(status_code=400, content={'message': 'Invalid JSON body'})

        if not isinstance(data, dict):
            return JSONResponse(status_code=400, content={'message': 'Body must be a JSON object'})

        config, err = _validate_image_gen_config(data)
        if err is not None:
            return err

        try:
            _image_gen_config_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(_image_gen_config_path, config, backup=False)
        except OSError as e:
            return JSONResponse(status_code=500, content={'message': f"Failed to write config: {e}"})

        from agent_cascade.tools.image_gen import _invalidate_image_gen_config
        _invalidate_image_gen_config()
        return {'status': 'ok'}

    @router.get('/api/image_gen/workflows')
    async def list_image_gen_workflows():
        """List available workflow files from the configured workflow_dir."""
        from agent_cascade.tools.image_gen import _get_image_gen_config, _list_workflows
        cfg = _get_image_gen_config()
        wf_dir = cfg.get('workflow_dir', '')
        if not wf_dir:
            # Fall back to the default workflows directory so the UI pulldown
            # is populated even before the user has saved any settings.
            wf_dir = str(Path(__file__).resolve().parent.parent / 'config' / 'workflows')
        return _list_workflows(wf_dir)

    @router.get('/api/image_gen/sdcpp_configs')
    async def list_image_gen_sdcpp_configs():
        """List available sdcpp model config files from the configured config_dir."""
        from agent_cascade.tools.image_gen import _get_image_gen_config, _list_sdcpp_configs
        cfg = _get_image_gen_config()
        sdcpp = cfg.get('sdcpp') or {}
        cfg_dir = sdcpp.get('config_dir', '') if isinstance(sdcpp, dict) else ''
        if not cfg_dir:
            # Fall back to the default sdcpp config dir so the UI pulldown is
            # populated even before the user has saved any settings.
            cfg_dir = str(Path(__file__).resolve().parent.parent / 'config' / 'sdcpp')
        return _list_sdcpp_configs(cfg_dir)

    return router


def build_parse_media_router() -> 'APIRouter':
    """Build the document-parse + media-upload route family as an APIRouter.

    Pure move out of `create_app`. Depends only on module globals
    (`DEFAULT_WORKSPACE`, `MAX_MEDIA_UPLOAD_BYTES`, plus `Path`/`logger`); the
    `_classify_upload` helper is kept nested here because it is only used by
    the upload route and closes over no `create_app` state. `File`,
    `UploadFile`, and `JSONResponse` are imported function-locally in this
    builder, so they are lazily imported. No `session` / `agent_pool` / event-loop / send-queue
    / `broadcast` closure.

    Routes (behavior-identical to the removed inline definitions):
      POST /api/parse          multipart document -> extracted text
      POST /api/media/upload   multipart media -> save_media_to_media path ref
    """
    from fastapi import APIRouter, File, UploadFile
    from fastapi.responses import JSONResponse

    router = APIRouter()

    @router.post('/api/parse')
    async def parse_document(file: UploadFile = File(...)):
        try:
            import shutil

            from agent_cascade.tools.simple_doc_parser import SimpleDocParser

            # Create a temporary directory inside the workspace
            temp_dir = Path(DEFAULT_WORKSPACE) / 'temp_uploads'
            temp_dir.mkdir(exist_ok=True)

            # file.filename is client-controlled: take only the basename so a
            # '../' or absolute component cannot escape temp_uploads (mirrors the
            # media-upload handler's "do NOT mirror /api/parse's raw-filename write"
            # note). A normal upload (plain filename) is unchanged.
            safe_name = Path(file.filename or '').name or 'upload'
            file_path = temp_dir / safe_name
            with file_path.open('wb') as buffer:
                shutil.copyfileobj(file.file, buffer)

            doc_extractor = SimpleDocParser({'structured_doc': False, 'work_dir': str(DEFAULT_WORKSPACE)})
            text = doc_extractor.call({'url': str(file_path)})

            # Clean up the temp file
            try:
                file_path.unlink()
            except Exception as cleanup_err:
                logger.warning(f"Failed to clean up temp file {file_path}: {cleanup_err}")

            return {'text': text, 'filename': file.filename}
        except Exception as e:
            logger.error(f"Failed to parse document: {e}")
            return JSONResponse(status_code=500, content={'message': str(e)})

    def _classify_upload(file: UploadFile):
        """Resolve ``(modality, ext_hint)`` for an uploaded media file.

        Modality comes from the MIME prefix (``image/*`` / ``audio/*`` /
        ``video/*``), else the filename extension against the single-source
        ``_MEDIA_EXTS_BY_MODALITY``. Images are MIME-gated (the server re-encodes
        to JPEG regardless of input format, so the input extension only needs to
        be PIL-openable — do NOT hard-gate images on a specific extension).
        Audio/video keep their extension as the save hint because the downstream
        decode path depends on the container.

        Raises:
            MediaStorageError: for anything that is not recognised media
            (surfaced to the client as a 400).
        """
        from agent_cascade.utils.media_utils import _MEDIA_EXTS_BY_MODALITY, MediaStorageError

        name = file.filename or ''
        ext = name.rsplit('.', 1)[1].lower() if '.' in name else ''
        ctype = (file.content_type or '').lower()

        if ctype.startswith('image/'):
            return 'image', ext
        if ctype.startswith('audio/'):
            return 'audio', ext
        if ctype.startswith('video/'):
            return 'video', ext
        # No usable MIME prefix: classify by extension (the user filename is only
        # ever a hint — save_media_to_media generates the stored name).
        for modality, exts in _MEDIA_EXTS_BY_MODALITY.items():
            if ext in exts:
                return modality, ext
        raise MediaStorageError(
            f"Unsupported media type for '{name}' (mime={file.content_type!r})."
        )

    @router.post('/api/media/upload')
    async def upload_media(file: UploadFile = File(...)):
        """Save an uploaded image/audio/video and return a path reference.

        Implements the media-as-links principle: the browser uploads the raw file
        over multipart HTTP (sidestepping the chat WS frame size cap) and receives
        ``{'path': <abs fwd-slash path>}`` to insert as ``![name](<path>)``. Raw
        base64 is produced only later, at the adapter boundary.
        """
        from agent_cascade.utils.media_utils import save_media_to_media, MediaStorageError
        try:
            data = await file.read()
            if len(data) > MAX_MEDIA_UPLOAD_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={'message': f'Media too large (max {MAX_MEDIA_UPLOAD_BYTES // (1024 * 1024)} MB).'},
                )
            modality, ext_hint = _classify_upload(file)
            # Server-generated, traversal-safe filename (user filename is a hint
            # only) — do NOT mirror /api/parse's raw-filename write.
            path = save_media_to_media(
                source=data, media_type=modality,
                source_name='user_upload', ext=ext_hint,
            )
            return {'path': path}
        except MediaStorageError as e:
            return JSONResponse(status_code=400, content={'message': str(e)})
        except Exception as e:
            logger.error(f"Media upload failed: {e}")
            return JSONResponse(status_code=500, content={'message': str(e)})

    return router


def _norm_root(x):
    # Normalize a root to the same canonical form path_security matches against
    # (resolve, then normcase + normpath — _is_path_allowed resolves each root
    # before _is_within compares) so dedup can never disagree with the match.
    # Returns None on failure — callers treat that as "include" (fail open), which
    # is safe because base_dir is the legitimate workspace either way.
    # Moved to module level (BUG_0504): pure (os/Path only), used only by
    # build_files_router's nested _current_extra_roots.
    try:
        return os.path.normcase(os.path.normpath(str(Path(x).resolve())))
    except (OSError, ValueError):
        return None


def build_mcp_router(agent_pool) -> 'APIRouter':
    """Build the MCP config route family as an APIRouter.

    Pure move out of `create_app`. `_mcp_config_path` was a `create_app` local and is
    recomputed here; `_read_mcp_config()` is kept nested because it closes over that
    path. `agent_pool` is the only closure dependency (POST /api/mcp-toggle reads
    `agent_pool.templates`). `Path`/`json`/`logger` are module globals; `JSONResponse`
    was a `create_app` factory-local, so it is lazily imported.

    Routes (behavior-identical to the removed inline definitions):
      GET  /api/mcp-config   read config/mcp_servers.json verbatim
      PUT  /api/mcp-config   validate + write the servers map
      GET  /api/mcp-status   per-server connection status
      POST /api/mcp-toggle   connect/disconnect one server live + persist 'enabled'
    """
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse

    router = APIRouter()

    # MCP server config lives at <config dir>/mcp_servers.json — the single source of truth
    # for MCP. The config dir honors the AGENT_CASCADE_CONFIG_DIR override, defaulting to the
    # project config/ dir.
    _mcp_config_path = settings.resolve_config_dir() / 'mcp_servers.json'

    def _read_mcp_config() -> dict | None:
        """Read config/mcp_servers.json. Returns None if the file is absent or unparseable,
        the parsed map otherwise. Each call re-reads from disk, so callers that mutate the
        result (e.g. persisting an 'enabled' flag) only affect their own copy."""
        if not _mcp_config_path.exists():
            return None
        try:
            return json.loads(_mcp_config_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return None

    @router.get('/api/mcp-config')
    async def get_mcp_config():
        """Return the MCP server config (config/mcp_servers.json) verbatim. {} if the
        file is absent. The gate denies a VIEWER (ADMIN_ONLY_READ); a controller may
        read raw secrets because it can already write them, and the WebUI editor PUTs
        this response back verbatim — masking here would corrupt the on-disk secrets.
        """
        return _read_mcp_config() or {}

    @router.put('/api/mcp-config')
    async def put_mcp_config(data: dict):
        """Validate and write the MCP server config to config/mcp_servers.json.

        Body is the servers map: {server_name: {command, args, url, env, enabled?, ...}, ...}.
        Validation reuses MCPManager.is_valid_mcp_servers (wrapped in its expected top-level form).
        """
        from agent_cascade.tools.mcp_manager import MCPManager
        if not MCPManager().is_valid_mcp_servers({'mcpServers': data}):
            return JSONResponse(status_code=400, content={'message': 'Invalid MCP server config'})
        try:
            _mcp_config_path.parent.mkdir(parents=True, exist_ok=True)
            _mcp_config_path.write_text(json.dumps(data, indent=2), encoding='utf-8')
        except OSError as e:
            return JSONResponse(status_code=500, content={'message': f'Failed to write MCP config: {e}'})
        return data

    @router.get('/api/mcp-status')
    async def get_mcp_status():
        """Return per-server connection status: [{name, enabled, connected, tool_count}].

        Servers and their `enabled` flag come from config/mcp_servers.json (single source of truth);
        live connection state is read from the MCPManager singleton under its lock. `_connected_servers`
        is keyed by "server_name:config_hash", so a server counts as connected if any key starts with
        "{name}:"; `_server_tools` is keyed by the bare server name.
        """
        servers = _read_mcp_config()
        if not isinstance(servers, dict):
            servers = {}

        connected_keys: list[str] = []
        tool_counts: dict[str, int] = {}
        try:
            from agent_cascade.tools.mcp_manager import MCPManager
            mgr = MCPManager()
            with mgr._mcp_lock:
                connected_keys = list(mgr._connected_servers.keys())
                tool_counts = {name: len(tools) for name, tools in mgr._server_tools.items()}
        except Exception as e:  # noqa: BLE001 — MCP package not installed / manager not initialized
            logger.debug('[mcp-status] MCPManager unavailable, reporting all disconnected: %s', e)

        status = []
        for name, cfg in servers.items():
            enabled = True
            if isinstance(cfg, dict) and 'enabled' in cfg:
                enabled = bool(cfg['enabled'])
            status.append({
                'name': name,
                'enabled': enabled,
                'connected': any(k.startswith(f'{name}:') for k in connected_keys),
                'tool_count': tool_counts.get(name, 0),
            })
        return status

    @router.post('/api/mcp-toggle')
    async def post_mcp_toggle(data: dict):
        """Toggle one MCP server on/off: connect or disconnect it live, then persist
        the 'enabled' flag in config/mcp_servers.json.

        Body: {"server_name": str, "enabled": bool}
        """
        server_name = data.get('server_name')
        enabled = data.get('enabled')
        if not server_name or not isinstance(server_name, str):
            return JSONResponse(status_code=400, content={
                'message': 'server_name (str) required'})
        if not isinstance(enabled, bool):
            return JSONResponse(status_code=400, content={
                'message': 'enabled (bool) required'})

        # Read the current config from disk (single source of truth).
        config = _read_mcp_config()
        if config is None:
            return JSONResponse(status_code=404, content={
                'message': 'mcp_servers.json missing or unreadable'})

        if not isinstance(config, dict) or server_name not in config:
            return JSONResponse(status_code=404, content={
                'message': f"Server '{server_name}' not in config"})

        if not isinstance(config[server_name], dict):
            return JSONResponse(status_code=400, content={
                'message': f"Config entry for '{server_name}' is not an object"})

        try:
            from agent_cascade.tools.mcp_manager import MCPManager
            mcp_mgr = MCPManager()
            templates = list(agent_pool.templates.values()) if agent_pool else []

            if enabled:
                server_cfg = {k: v for k, v in config[server_name].items()
                              if k != 'enabled'}
                success = mcp_mgr.connect_server(server_name, server_cfg, templates)
            else:
                success = mcp_mgr.disconnect_server(server_name, templates)
        except Exception as e:
            logger.warning('[mcp-toggle] MCPManager error: %s', e, exc_info=True)
            return JSONResponse(status_code=500, content={
                'message': f'MCPManager error: {e}'})

        if not success:
            return JSONResponse(status_code=500, content={
                'message': f"Failed to {'enable' if enabled else 'disable'} "
                           f"server '{server_name}'"})

        # Persist the enabled state.
        config[server_name]['enabled'] = enabled
        try:
            _mcp_config_path.write_text(json.dumps(config, indent=2),
                                        encoding='utf-8')
        except OSError as e:
            logger.warning('[mcp-toggle] persist failed: %s', e)
            return JSONResponse(status_code=500, content={
                'message': f'Connected but failed to persist config: {e}'})

        return {'server_name': server_name, 'enabled': enabled}

    return router


def build_static_router() -> 'APIRouter':
    """Build the SPA static-asset route family as an APIRouter.

    Pure move out of `create_app`. `web_ui_dir` was a `create_app` local and is
    recomputed here with the original expression (served root unchanged);
    `_NO_CACHE_HEADERS` is likewise recomputed. `os`/`Path`/`logger`/`_is_within`
    are module globals; `FileResponse`/`JSONResponse` were `create_app`
    factory-locals, so they are lazily imported. Zero closure dependencies.

    Registration ORDERING MATTERS: `/{path:path}` is a catch-all GET and MUST stay
    registered AFTER every other GET route (and before the POST parse/upload
    router). The `include_router` call therefore stays at the same source site as the
    original inline routes, so relative order is preserved.

    Routes (behavior-identical to the removed inline definitions):
      GET /                serve index.html (no-cache)
      GET /{path:path}     serve static asset with containment check + SPA fallback
    """
    from fastapi import APIRouter
    from fastapi.responses import FileResponse, JSONResponse

    router = APIRouter()

    # api_server.py is inside agent_cascade/, but web_ui/ is at the project root — go one level up
    web_ui_dir = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'web_ui'))

    # Validate that the web UI directory actually exists before serving static files
    if not os.path.isdir(web_ui_dir):
        logger.warning('Web UI directory does not exist: %s — static file serving will fail', web_ui_dir)

    # Dev tool: serve the frontend with no-cache so JS/CSS edits take effect on a
    # normal page refresh instead of being served from the browser's memory/disk cache.
    _NO_CACHE_HEADERS = {'Cache-Control': 'no-store, max-age=0, must-revalidate'}

    @router.get('/')
    async def serve_index():
        return FileResponse(os.path.join(web_ui_dir, 'index.html'), headers=_NO_CACHE_HEADERS)

    @router.get('/{path:path}')
    async def serve_static(path: str):
        file_path = os.path.normpath(os.path.join(web_ui_dir, path))
        # Resolve both candidate and served root through symlinks/junctions before
        # containment. The root dir itself is servable (== root). Reusing the canonical
        # _is_within guard keeps the trailing-separator sibling-prefix check that the
        # normpath trap depends on. Fail closed on any resolution error.
        try:
            candidate = os.path.realpath(file_path)
            root = os.path.realpath(web_ui_dir)
        except OSError:
            return JSONResponse(status_code=403, content={'message': 'Forbidden'})
        if not _is_within(Path(candidate), Path(root)):
            return JSONResponse(status_code=403, content={'message': 'Forbidden'})
        if os.path.isfile(file_path):
            return FileResponse(file_path, headers=_NO_CACHE_HEADERS)
        # SPA fallback
        return FileResponse(os.path.join(web_ui_dir, 'index.html'), headers=_NO_CACHE_HEADERS)

    return router


def build_files_router(agent_pool) -> 'APIRouter':
    """Build the file/session-IO route family as an APIRouter.

    Pure move out of `create_app`. `agent_pool` is the closure dependency.
    `_current_extra_roots()` is kept nested here (it closes over `agent_pool` and is
    only used by GET /api/file); the pure `_norm_root` it calls now lives at module
    level. `os`/`asyncio`/`Path`/`logger`/`_is_path_allowed`/`_scan_sessions_sync`/
    `DEFAULT_WORKSPACE`/`FIND_FILE_MAX_DEPTH` are module globals;
    `Request`/`FileResponse`/`JSONResponse` were `create_app` factory-locals, so they
    are lazily imported.

    Routes (behavior-identical to the removed inline definitions):
      GET  /api/sessions   list session logs
      GET  /api/file       serve a file within allowed roots (incl. session extra paths)
      POST /api/find_file  recursive filename search under the live workspace
    """
    from fastapi import APIRouter, Request
    from fastapi.responses import FileResponse, JSONResponse

    router = APIRouter()

    # Resolve the session's extra work folders (RO + RW) at REQUEST time so /api/file
    # can serve images that live in extra paths. It ALSO
    # supplies the session's LIVE workspace root (om.base_dir) when it differs from the
    # import-time DEFAULT_WORKSPACE, so files under a relocated/renamed live workspace
    # render in the WebUI instead of 403. Read per-request (no caching) so live config
    # changes (config_handlers.set_extra_work_folders, om.set_base_dir) take effect on
    # the very next fetch. Returns [] when there is no pool/OM, keeping behavior
    # identical to the built-in [media, workspace] roots. MUST be nested here:
    # agent_pool is a closure parameter of this builder.
    def _current_extra_roots():
        om = getattr(agent_pool, 'operation_manager', None) if agent_pool else None
        if om is None:
            return []
        roots = (list(getattr(om, 'extra_work_folders_ro', []) or [])
                 + list(getattr(om, 'extra_work_folders_rw', []) or []))
        # Also allow the LIVE workspace root when it differs from
        # DEFAULT_WORKSPACE. getattr(om, 'base_dir', None) is MANDATORY (not om.base_dir)
        # — the test stub _ExtraRootsOm has no base_dir attribute and a bare access would
        # raise AttributeError inside the request handler. Dedup is hygiene, not
        # correctness; on normalization failure we fail open (include the root).
        base_dir = getattr(om, 'base_dir', None)
        if base_dir is not None and str(base_dir).strip():
            base_norm = _norm_root(base_dir)
            default_norm = _norm_root(DEFAULT_WORKSPACE)
            if base_norm is None or default_norm is None or base_norm != default_norm:
                roots.insert(0, Path(base_dir))
        return roots

    @router.get('/api/sessions')
    async def api_list_sessions():
        from agent_cascade.instance_id import get_session_log_dir
        log_dir = get_session_log_dir(agent_pool)

        if not log_dir.exists():
            return {'sessions': []}

        # Offload blocking I/O to a thread so the event loop stays responsive.
        sessions = await asyncio.to_thread(_scan_sessions_sync, log_dir)
        return {'sessions': sessions}

    @router.get('/api/file')
    async def api_serve_file(path: str):
        # Clean file:/// if present
        if path.startswith('file:///'):
            path = path[8:]
        elif path.startswith('file://'):
            path = path[7:]

        # Support for windows paths like n:/...
        # Sometimes file:///N:/... gets parsed as N:/...

        # Security check: ensure path is within allowed roots (incl. session extra paths)
        if not _is_path_allowed(path, extra_roots=_current_extra_roots()):
            logger.warning(f"Blocked access to disallowed path via /api/file: {path}")
            return JSONResponse(status_code=403, content={'message': 'Access denied'})

        try:
            if os.path.isfile(path):
                return FileResponse(path)
        except OSError as e:
            logger.error(f"Error serving file {path}: {e}")
            return JSONResponse(status_code=500, content={'message': 'Internal server error'})

        return JSONResponse(status_code=404, content={'message': 'File not found'})

    @router.post('/api/find_file')
    async def find_file(request: Request):
        try:
            data = await request.json()
            filename = data.get('filename')
            if not filename:
                return JSONResponse(status_code=400, content={'message': 'Filename required'})

            base_dir = Path(DEFAULT_WORKSPACE)
            if agent_pool and hasattr(agent_pool, 'operation_manager') and agent_pool.operation_manager:
                base_dir = agent_pool.operation_manager.base_dir

            matches = []

            # Simple recursive search, ignoring common large/irrelevant directories
            ignore_dirs = {'.git', 'node_modules', '__pycache__', '.pytest_cache', 'venv', 'env', '.env'}

            # Termination guards for the recursive walk: a realpath visited-set breaks
            # symlink/junction loops, and the depth cap bounds stack use for abnormally
            # deep trees. Neither prunes content of a normal tree (no aliasing, depth <= cap).
            seen_dirs = set()

            def search_dir(current_dir, depth=0):
                try:
                    if depth > FIND_FILE_MAX_DEPTH:
                        return
                    try:
                        key = os.path.realpath(str(current_dir))
                    except OSError as e:
                        logger.debug(f"Cannot resolve directory (skipping): {e}")
                        return
                    if key in seen_dirs:
                        return
                    seen_dirs.add(key)
                    for item in current_dir.iterdir():
                        if item.is_dir() and item.name not in ignore_dirs:
                            search_dir(item, depth + 1)
                        elif item.is_file() and item.name == filename:
                            matches.append(str(item.absolute()))
                except (PermissionError, OSError) as e:
                    logger.debug(f"Cannot access directory during search (skipping): {e}")

            search_dir(base_dir)

            return {'matches': matches}
        except Exception as e:
            logger.error(f"Failed to find file: {e}")
            return JSONResponse(status_code=500, content={'message': str(e)})

    return router


def _cors_kwargs() -> dict:
    """SEC-11: CORS config for the management API.

    The WebUI is same-origin (served by this server), so a cross-origin credentialed
    request is never required. Credentials are always dropped (kills the browser-driven
    CSRF vector against the unauthenticated management endpoints) and origins are
    restricted to local ones (localhost / 127.0.0.1 on any port) by default. An explicit
    list may be supplied via AGENT_CASCADE_CORS_ORIGINS (comma-separated) for a separate
    dev server; when set, the local-origins regex is ignored.
    """
    _cors_env = os.getenv('AGENT_CASCADE_CORS_ORIGINS', '').strip()
    if _cors_env:
        return {
            'allow_origins': [o.strip() for o in _cors_env.split(',') if o.strip()],
            'allow_origin_regex': None,
            'allow_credentials': False,
        }
    return {
        'allow_origins': [],
        'allow_origin_regex': r'https?://(localhost|127\.0\.0\.1)(:\d+)?',
        'allow_credentials': False,
    }


async def _audit_event(method, route, status, key_id, role, ip, dur_ms=0):
    """Best-effort audit write shared by the REST gate (install_auth_gate) and the
    WS gate (ws_chat). Module-level so both scopes resolve it. Never raises."""
    try:
        from agent_cascade.audit import get_audit_logger
        al = get_audit_logger()
        if not al.enabled:
            return
        await asyncio.to_thread(
            al.record, method=method, route=route, result=status,
            key_id=key_id, role=role, ip=ip, dur_ms=dur_ms,
        )
    except Exception:
        pass


def install_auth_gate(app, *, sessions=None):
    """Install the auth gate middleware on ``app`` (single source of truth).

    Both ``create_app`` (production) and the auth-gate tests build their app through
    this function, so the enforced-mode behavior (401 no-key / 403 viewer-on-mutation /
    429 rate-limit) is exercised against the exact middleware that ships. All policy
    decisions delegate to ``agent_cascade.auth``; nothing here is duplicated there.

    Install AFTER ``CORSMiddleware`` so preflight ``OPTIONS`` is answered by CORS (the
    gate classifies OPTIONS as 'open' and passes it through). INERT when
    ``auth_state()=="disabled"`` (loopback bind + no key) -> byte-identical to no gate.

    ``sessions`` is the api_sessions dict for the legacy session_token handshake path;
    pass the production dict in ``create_app``. ``None`` means no session-token
    acceptance (fine for a read-only/mutation-only test app).
    """
    from fastapi.responses import JSONResponse
    from agent_cascade import auth as _auth
    from agent_cascade import settings as _auth_settings
    import math as _math
    import time as _time

    api_sessions = sessions if sessions is not None else {}

    @app.middleware('http')
    async def _ac_auth_gate(request, call_next):
        if _auth.auth_state() == 'disabled':
            return await call_next(request)

        method = request.method
        path = request.url.path
        cls = _auth.classify(method, path)
        headers = dict(request.headers)
        query = dict(request.query_params)
        # One authenticate() reused for BOTH the rate-limit bucket principal and the
        # authorization verdict (was called twice on every non-loopback mutation).
        result = _auth.authenticate(headers, query, api_sessions)
        # Reverse-proxy aware client IP. Default (unset AGENT_CASCADE_TRUST_PROXY)
        # is the socket peer — byte-identical to before. Under the opt-in, the
        # leftmost X-Forwarded-For is used so a localhost reverse proxy cannot make
        # every remote client look like 127.0.0.1 (which would defeat both the
        # loopback rate-limit exemption and the audit IP).
        client_ip = _auth.best_client_ip(headers, request.client.host if request.client else None)
        loopback_client = _auth.is_loopback_ip(client_ip)

        # Rate limiting (loopback-exempt) runs BEFORE the 'open' short-circuit:
        # /api/handshake is an OPEN bootstrap route (it issues the session_token) and
        # MUST still be throttled, so it cannot hide behind the open early-return.
        if not loopback_client:
            group = _auth.route_rate_group(method, path)
            if group is not None:
                # Bucket per credential(key-id hash)+IP so one abusive key neither
                # shares nor burns another's quota. The principal here is only for
                # bucketing — validity/role is decided later by authorize().
                principal = result.key_id  # reuse the single authenticate() above
                per_min = {
                    'handshake': _auth_settings.RATE_LIMIT_HANDSHAKE_PER_MIN,
                    'approve': _auth_settings.RATE_LIMIT_APPROVE_PER_MIN,
                    'slow': _auth_settings.RATE_LIMIT_SLOWROUTE_PER_MIN,
                    'mutating': _auth_settings.RATE_LIMIT_MUTATING_PER_MIN,
                }[group]
                retry = _auth.check_rate_limit(f'{group}:{principal}:{client_ip}', per_min)
            else:
                retry = 0.0
            if retry > 0.0:
                await _audit_event(method, path, 429, _auth.KEY_NONE, 'none', client_ip)
                return JSONResponse(
                    status_code=429,
                    content={'message': 'Too Many Requests'},
                    headers={'Retry-After': str(max(1, int(_math.ceil(retry))))},
                )

        if cls == 'open':
            return await call_next(request)

        verdict = _auth.authorize(cls, result)  # `result` computed once above
        if verdict == 'unauth':
            await _audit_event(method, path, 401, result.key_id, 'none', client_ip)
            return JSONResponse(status_code=401, content={'message': 'Authentication required'})
        if verdict == 'forbidden':
            await _audit_event(method, path, 403, result.key_id, 'viewer', client_ip)
            return JSONResponse(status_code=403, content={'message': 'Insufficient privileges'})

        request.state.ac_role = result.role
        request.state.ac_key_id = result.key_id

        _t0 = _time.monotonic()
        response = await call_next(request)
        dur_ms = int((_time.monotonic() - _t0) * 1000)
        # Audit every mutation + any server error (failed auth already audited above).
        if cls == 'mutating' or response.status_code >= 500:
            await _audit_event(method, path, response.status_code, result.key_id, result.role, client_ip, dur_ms)
        return response



def _resolve_root_session_name(config=None, *, env=None, load_fn=None):
    """Root session name: AGENT_CASCADE_ROOT_NAME env > config > persisted file.

    Unset env preserves the pre-existing config / load_session_name() chain.
    """
    if env is None:
        env = os.environ.get('AGENT_CASCADE_ROOT_NAME')
    if env:
        return env
    if (config or {}).get('session_name'):
        return config['session_name']
    if load_fn is None:
        from agent_cascade.session_state_store import load_session_name
        load_fn = load_session_name
    return load_fn()


def _root_mint_kwargs(sys_content, *, env=None):
    """Kwargs for the boot root mint.

    AGENT_CASCADE_ROOT_AGENT_CLASS set: pass agent_class and blank ONLY the
    system_message_content argument so the funnel resolves that class's soul;
    the caller keeps its own (non-empty) ``sys_content`` for the ``if sys_content:``
    guard. Unset: byte-identical to the pre-existing call (default agent_class).
    """
    if env is None:
        env = os.environ.get('AGENT_CASCADE_ROOT_AGENT_CLASS')
    if env:
        return {'system_message_content': '', 'agent_class': env}
    return {'system_message_content': sys_content}


def create_app(agents, agent_pool, config=None, auto_security=True):
    """
    Create the FastAPI application.

    Args:
        agents:         List of Agent objects (orchestrator first, then agent instances)
        agent_pool:     The AgentPool instance
        config:         Optional chatbot config dict
        auto_security:  Whether to start with Auto-Ask Security mode enabled.
                        Defaults to True (enabled by default for safety).
    """
    from agent_cascade.log import install_uvicorn_log_bridge, logger

    from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, JSONResponse

    config = config or {}

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _lifespan(_app):
        # ── Startup (was @app.on_event('startup')) ──────────────────────
        # Take over uvicorn's loggers now that uvicorn has applied its
        # LOGGING_CONFIG (its dictConfig wipes handlers, so this cannot run earlier).
        try:
            install_uvicorn_log_bridge()
        except Exception as e:  # noqa: BLE001 - logging setup must never block startup
            logger.warning(f"uvicorn log bridge install failed (non-critical): {e}")

        # Create the send queue against THIS loop before spawning the sender task so it is
        # bound to the correct (current) event loop, not a stale one from create_app() time.
        _get_send_queue()
        asyncio.create_task(_sender_loop())
        asyncio.create_task(_approval_loop())
        # Quiet-period status heartbeat so a lost `done` frame cannot leave
        # the UI stuck on "Generating..." until a page refresh.
        asyncio.create_task(_idle_status_loop())
        # Idle AFK re-nudge catch-up — re-checks the cooldown every tick so an
        # idle agent is re-nudged on the 5-min cadence, not just once (restores pre-v0.2.81
        # browser behavior). Reuses the same locked _afk_maybe_nudge, so no double-fire.
        asyncio.create_task(_afk_nudge_loop())
        # Periodic DNA-cohort accumulation pass — settings-gated,
        # default OFF (idles), long-interval, runs the scan off-loop via to_thread and
        # only PREPARES human-approve cut artifacts. Never commits/reloads/edits dna.py.
        asyncio.create_task(_dna_cohort_loop())
        # Periodic judge-guard measurement pass — settings-gated, default OFF
        # (idles), long-interval, runs the LLM-calling measurement off-loop
        # via to_thread. Never on the turn hot path.
        asyncio.create_task(_judge_guard_loop())

        # Start-on-boot: if the Telegram bridge toggle was persisted ON, start the
        # in-process daemon thread now (uvicorn is serving, so the client can reach AC).
        tg_sup = getattr(agent_pool, 'telegram_supervisor', None) if agent_pool else None
        _bridge_on = tg_sup and getattr(getattr(agent_pool, 'settings', None), 'telegram_bridge_enabled', PoolSettings.telegram_bridge_enabled)
        if _bridge_on:
            try:
                tg_sup.start()
            except Exception as e:
                logger.warning(f"Telegram bridge start-on-boot failed (non-critical): {e}")

        # Restart-complete notice (best-effort). The sentinel is set by
        # restart_server_process() right before os.execl and inherited by this
        # process. Pop it FIRST so a crash mid-notice can't poison a later boot; env
        # vars don't survive a dead process, so there's no cross-boot leak (unlike a
        # sentinel file).
        if os.environ.pop('_AC_RESTART_IN_PROGRESS', None) is not None:
            if _bridge_on:
                try:
                    tg_sup.notify_restart_complete('✅ Restart complete — the server is back up.')
                except Exception as e:  # a failed notice must never break boot
                    logger.debug(f"Telegram restart-complete notice failed (non-critical): {e}")

        # Register dismissal callback for real-time UI tab removal when LLM calls dismiss_agent
        if agent_pool and hasattr(agent_pool, 'on_dismissed'):
            def _on_dismiss_callback(instance_name, log_path):
                """Fire a state broadcast when an agent is dismissed (runs from tool thread).

                Uses agent_pool._ws_loop to access the event loop set by run_agent_thread.
                Handles all dismissals: both LLM-initiated (during active generation cycle)
                and UI-initiated (via terminate_agent_instance handler).
                """
                ws_loop = getattr(agent_pool, '_ws_loop', None)
                # Pass ws_loop explicitly: this callback runs from a worker thread with no
                # running loop, so omitting the arg would fall back to "most recently created"
                # queue, which may be bound to a DIFFERENT loop than ws_loop — reproducing the
                # "Queue is bound to a different event loop" error this fix prevents.
                _sq = _get_send_queue(ws_loop) if ws_loop else None
                if ws_loop and not ws_loop.is_closed() and _sq:
                    try:
                        msg = {'type': 'dismissal', 'instance_name': instance_name}
                        asyncio.run_coroutine_threadsafe(_sq.put(msg), ws_loop)
                    except Exception as e:
                        logger.debug(f"Dismissal callback failed (non-critical): {e}")
                else:
                    logger.warning(f"Dismissal broadcast skipped for {instance_name}: ws_loop={ws_loop}, closed={ws_loop.is_closed() if ws_loop else 'N/A'}, queue={'yes' if _sq else 'no'}")

            agent_pool.on_dismissed(_on_dismiss_callback)

        yield

        # ── Shutdown (was @app.on_event('shutdown')) ────────────────────
        if settings.ENABLE_STACK_SWAP and settings.SNAPSHOT_AUTOSAVE_ENABLED and agent_pool:
            if not getattr(agent_pool, '_stack_saved_on_exit', False):
                agent_pool._stack_saved_on_exit = True
                try:
                    from agent_cascade import snapshot
                    await asyncio.to_thread(snapshot.snapshot_stack, agent_pool, trigger='shutdown')
                except Exception as e:
                    logger.warning('[STACK_SWAP] shutdown event autosave failed (non-fatal): %s', e)

    app = FastAPI(title='AgentCascade API', lifespan=_lifespan)

    # Ensure media directory exists at startup (non-critical fallback)
    from agent_cascade.utils.media_utils import MediaStorageError, get_images_dir
    try:
        get_images_dir()  # Creates /logs/media/images/ if needed
    except MediaStorageError as e:
        logger.warning(f"Media directory unavailable at startup (will fall back to base64): {e}")

    # Attach the Telegram bridge supervisor here (single source of truth) so EVERY launcher
    # that calls create_app() gets it — start_api_server.py and start_multi_agent.py both run
    # their own uvicorn and never execute this module's __main__ block, so attaching only there
    # silently left agent_pool.telegram_supervisor unset on the production path. The base URL is
    # resolved lazily at start time from agent_pool.server_info (set by the launcher before
    # server.run()); NOT started here — uvicorn has not bound yet. Start-on-boot happens in the
    # startup event; the UI toggle drives it at runtime via the config handler. The bridge runs
    # as an in-process daemon thread (nothing to orphan on os._exit(0) restart). Non-critical:
    # a construction failure must never crash app creation.
    if agent_pool is not None:
        try:
            from agent_cascade.telegram_bridge.supervisor import TelegramBridgeSupervisor
            if getattr(agent_pool, 'telegram_supervisor', None) is None:
                agent_pool.telegram_supervisor = TelegramBridgeSupervisor(
                    ac_base_url='',          # resolved lazily from agent_pool.server_info at spawn
                    agent_pool=agent_pool,
                    project_root=Path(__file__).resolve().parent.parent,  # repo root (config/secrets.json)
                )
        except Exception as e:
            logger.warning('[INIT] Telegram bridge supervisor init failed (non-critical): %s', e)

        # AFK idle auto-reply state — initialized EXPLICITLY (not lazily via getattr): two
        # concurrent run-end threads must share ONE lock and ONE timestamp. See afk_should_nudge().
        agent_pool._afk_last_nudge_ts = 0.0     # monotonic seconds; 0 = never nudged
        agent_pool._afk_nudge_lock = threading.Lock()
        # AFK admin-mode in-flight lease (monotonic ts; 0 = not in flight), owned by the
        # _afk_admin_nudge daemon thread. A dead daemon never clears it, so afk_should_nudge()
        # also self-expires the lease after AFK_ADMIN_LEASE_TTL.
        agent_pool._afk_admin_in_flight_ts = 0.0

    # Initialize concurrency control for Security advisor checks.
    # Security runs on a separate daemon thread, so we use RLock-based locking
    # (created lazily in security_handler.py) to prevent unlimited parallelism
    # and allow reentrant acquisition for nested security checks.

    # ── current_auto_security property alias ────────────────
    # The live flag lives on the process-level runtime_state.state singleton
    # (single owner of UI-settable state). This per-instance descriptor keeps all
    # existing getattr(app, 'current_auto_security', ...) read sites and direct
    # assignments working unchanged. We give THIS app its own lightweight subclass
    # carrying the property — each create_app() call produces an independent class,
    # so multiple apps in one process never share state (no shared-class mutation).
    _auto_sec_pool = agent_pool

    def _get_current_auto_security(self):
        return bool(_runtime_state.auto_security)

    def _set_current_auto_security(self, value):
        _auto_sec_pool.set_auto_security(bool(value))

    _app_cls = type(app)
    # Reuse the class if it already serves this exact pool (idempotent re-creation),
    # otherwise mint a fresh per-app subclass.
    if getattr(_app_cls, '_auto_security_pool_ref', None) is not _auto_sec_pool:
        _new_cls = type(f'_FastAPI_{id(app)}', (_app_cls,), {})
        _new_cls.current_auto_security = property(
            _get_current_auto_security, _set_current_auto_security)
        _new_cls._auto_security_pool_ref = _auto_sec_pool  # marker: which pool this class serves
        app.__class__ = _new_cls

    # Initialize Auto-Ask Security mode state. The value is already the singleton's
    # value (state.auto_security defaults True and was seeded by the pool), so this
    # setter call is a no-op — but it keeps the auto_security parameter contract at
    # create_app() intact (a real change would still route through the single writer).
    app.current_auto_security = auto_security

    app.add_middleware(
        CORSMiddleware,
        allow_methods=['*'],
        allow_headers=['*'],
        **_cors_kwargs(),
    )

    # ── Global auth gate (single source of truth = install_auth_gate +
    # agent_cascade.auth) is registered right after CORS via install_auth_gate() at the
    # api_sessions definition below (it needs the session dict). INERT when
    # auth_state()=="disabled" (loopback bind + no key) -> byte-identical to today.

    # ── Unified architecture imports ───────────────────────────
    from agent_cascade.api_integration import (_build_agents_list, _get_approvals, _resolve_max_tokens,
                                               build_state_from_pool,
                                               create_main_agent_instance)
    from agent_cascade.api_integration_pkg.state_builder import build_instance_status_from_pool
    from agent_cascade.run_agent_unified import run_agent_thread_unified
    from agent_cascade.ws_handlers import WsMessageHandler

    # ── Helpers ───────────────────────────────────────────────────────────
    def _load_session_history(name, agent_pool):
        """Load session history into the pool from log files.

        Returns the loaded root's canonical identity (which may carry a birth
        stamp), or False on failure. The pool already has the data after
        load_session_from_log().
        """
        # Skip loading if fresh session requested (e.g., via --fresh CLI flag)
        if config.get('fresh_session'):
            return False

        try:
            if not agent_pool:
                return False

            from agent_cascade.instance_id import get_session_log_dir
            log_dir = get_session_log_dir(agent_pool)

            # Orchestrator logs might be named session_NAME.jsonl or follow the agent instance pattern
            path = log_dir / f"session_{name}.jsonl"
            if not path.exists():
                # Try finding a log matching any agent_class prefix (handles lowercase naming like orchestrator_Maine_*.jsonl)
                potential = list(log_dir.glob(f"*_{name}_*.jsonl"))
                if potential:
                    potential.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                    path = potential[0]

            if not path.exists():
                return False

            # Use the AgentPool's standardized loading logic to handle slicing
            # and system message preservation
            _ensure_session_file_for_log(str(path), log_dir)
            status = agent_pool.load_session_from_log(str(path), target_instance=name)
            if status.startswith('Error'):
                logger.error(f"Failed to load session {name} via pool: {status}")
                return False

            roots = [inst_name for inst_name, inst in agent_pool.instances.items()
                     if getattr(inst, 'parent_instance', None) is None]
            return roots[0] if roots else name
        except Exception as e:
            logger.error(f"Failed to load session history: {e}")
        return False

    # ── Shared session state ──────────────────────────────────────────────
    # Active session name is server-wide persisted state (config/session_state.json)
    # so it survives a restart. Precedence: AGENT_CASCADE_ROOT_NAME env >
    # explicit config arg > persisted file > default. The env var is the most
    # specific signal; an explicit config session_name wins over the persisted
    # file (and is what tests rely on); when no config arg is given, the persisted file provides the
    # server-wide resume value and load_session_name() falls back to the
    # default ('Maine') when the file is absent.
    default_session_name = _resolve_root_session_name(config)
    session: Dict[str, Any] = {
        'agent_index': 0,
        'session_name': default_session_name,
        'generating': False,
        'stop_requested': False,
        'generation_id': 0,         # Increment on each run to prevent stale appends
    }
    # Initial load — boot restore takes precedence when ENABLE_STACK_SWAP + STACK_RESTORE_ON_BOOT are set
    boot_stack_env = None
    if agent_pool is not None and settings.ENABLE_STACK_SWAP:
        from agent_cascade import snapshot
        # A hard crash while a job stack was foregrounded leaves the
        # persisted active pointer naming a now-dead `job-*` instance. Reconcile it BEFORE
        # load_boot_stack so boot resumes the real session (nearest parked main snapshot)
        # rather than a throwaway job persona. Inert (no-op) when active is not `job-*`.
        from agent_cascade.job_driver import reconcile_job_boot
        reconcile_job_boot(agent_pool)
        if settings.STACK_RESTORE_ON_BOOT:
            boot_stack_env = snapshot.load_boot_stack(agent_pool)

    if agent_pool and boot_stack_env is not None:
        try:
            # Boot restore of a frozen stack: the re-drive driver is the sole wake
            # source for REISSUE members (they land SLEEPING, skipped by the
            # normalization pass below).
            snapshot.activate_stack(agent_pool, boot_stack_env, resume_on_activate=True)
            # A boot-restore has no live run threads, so normalize any
            # restored instance left in a live-run state (RUNNING/SLEEPING/COMPLETING)
            # to IDLE — otherwise the engine's IDLE->RUNNING entry guard rejects the
            # first run and strands queued messages. (Boot-restore exception to the
            # "never blanket" rule, which is correct for runtime swaps.)
            snapshot.normalize_boot_restore_states(agent_pool)
            # Post-restore halt sweep: the boot-time reconcile in shared_init ran
            # BEFORE restore_fleet_snapshot repopulated _compression_halted from
            # the envelope, so any previous-process strays are still set.  Re-run
            # the sweep now that the sets are populated (BUG_0495 Part 2).
            # Boot-only: force=True is unsafe during a runtime swap.
            try:
                from agent_cascade.pool.lifecycle import reconcile_stranded_halts
                _reclaimed = reconcile_stranded_halts(agent_pool)
                if _reclaimed:
                    logger.info(
                        '[INIT] Post-restore halt sweep reclaimed %d stranded compression halt(s)',
                        _reclaimed)
            except Exception as _halt_exc:
                logger.warning(
                    '[INIT] Post-restore halt sweep failed (non-fatal): %s', _halt_exc)
            # Only re-point when the seeded session name is gone. A still-valid
            # restored session (e.g. a non-root user session inside a paused stack) must
            # not be downgraded to the stack root. The common
            # single-root resume has _cur == root already present, so the guard is a no-op.
            _cur = session['session_name']
            if _cur not in agent_pool.instances:
                roots = [n for n, i in agent_pool.instances.items()
                         if getattr(i, 'parent_instance', None) is None]
                session['session_name'] = roots[0] if roots else default_session_name
            # Diagnostic: record the restored root's state immediately after
            # activate_stack — a not-cleanly-IDLE boot root would be rejected by the
            # engine's IDLE→RUNNING entry guard on the first run.
            _root_inst = agent_pool.instances.get(session['session_name'])
            logger.debug(
                '[STACK_SWAP] boot restore: root=%s state=%s',
                session['session_name'],
                getattr(getattr(_root_inst, 'state', None), 'name', None))
        except Exception as e:
            logger.critical('[STACK_SWAP] boot restore failed mid-restore: %s', e, exc_info=True)

    if agent_pool and boot_stack_env is None and not agent_pool.instances:
        loaded_identity = _load_session_history(default_session_name, agent_pool)
        if loaded_identity:
            session['session_name'] = loaded_identity
            if settings.ENABLE_STACK_SWAP:
                from agent_cascade import snapshot
                snapshot.register_active_stack(loaded_identity)
        # Validate partial success: instance exists but has no conversation data beyond system message
        if loaded_identity:
            inst = agent_pool.get_instance(loaded_identity)
            if inst and hasattr(inst, 'conversation'):
                conv_len = len(inst.conversation)
                if conv_len <= 1:
                    logger.warning(
                        f"Session load reported success for '{default_session_name}' "
                        f"but conversation has only {conv_len} message(s) — treating as fresh session"
                    )
                    loaded_identity = False  # Fall through to fallback creation below
                else:
                    # A real session was hydrated from disk on boot. Arm a one-shot
                    # KV restore that the engine consumes the FIRST time this instance holds a
                    # slot (engine/turn_setup.py). Do NOT restore here: no slot is held at boot
                    # and resolve_held_endpoint is cursor-based, so a load now could evict a
                    # sibling.
                    inst._boot_kv_restore_pending = True

        # If log loading failed, create an empty instance so build_state_from_pool() doesn't return None.
        # This mirrors how the original branch always had session['history'] = [] even on load failure.
        if not loaded_identity:
            existing_root = agent_pool.get_instance(session['session_name'])
            if existing_root is None and settings.ENABLE_STACK_SWAP:
                resolved = agent_pool._resolve_instance_name(default_session_name, allow_display=True)
                existing_root = agent_pool.get_instance(resolved)
            if existing_root is not None:
                session['session_name'] = existing_root.instance_name
            else:
                try:
                    # Extract system message from the orchestrator agent (first in agents list)
                    sys_content = _extract_system_message(agents[0]) if agents else ''
                    if sys_content:
                        created = create_main_agent_instance(
                            pool=agent_pool,
                            instance_name=default_session_name,
                            **_root_mint_kwargs(sys_content),
                        )
                        if created is not None and getattr(created, 'instance_name', None):
                            session['session_name'] = created.instance_name
                            if settings.ENABLE_STACK_SWAP:
                                from agent_cascade import snapshot
                                snapshot.register_active_stack(created.instance_name)
                except Exception as e:
                    logger.error(f"Failed to create fallback main agent instance: {e}")
                    logger.warning('Server starting without main agent instance — first user message may fail')

    # ── Scheduled quick jobs (BUG_0377) ──────────────────────────────────────
    # Time-trigger layer over SOLO quick jobs. Placed AFTER the full boot-restore /
    # fresh-session if-chain (NOT inside either branch) so it runs on EVERY boot.
    # Started when ENABLE_JOB_SCHEDULER is on OR the schedule store already holds an
    # enabled schedule (a saved job implies a running scheduler; the flag then only
    # forces a start with zero schedules — it cannot veto existing enabled jobs,
    # being a plain bool with no "explicitly off" state). Inert only when the flag
    # is off AND no enabled schedule exists. reconcile first normalises overdue
    # interval/cron next_fire_at (no back-fill of missed fires), then the daemon
    # tick thread is started. atexit inside _ensure_job_scheduler requests a clean
    # shutdown; the explicit join in stop() runs there too.
    try:
        from agent_cascade.job_scheduler import (
            reconcile_scheduler_boot, should_start_scheduler,
            _ensure_job_scheduler)
        if agent_pool and should_start_scheduler(
                agent_pool, getattr(settings, 'ENABLE_JOB_SCHEDULER', False)):
            reconcile_scheduler_boot(agent_pool)
            _ensure_job_scheduler(agent_pool).start()
            logger.info('[SCHED] job scheduler started')
    except Exception as _sched_exc:
        # A scheduler failure (import included) must never block server startup.
        logger.exception('[SCHED] failed to start job scheduler (non-fatal): %s', _sched_exc)

    # ── E2E Encryption State ─────────────────────────────────────────────
    server_private_key = x25519.X25519PrivateKey.generate()
    server_public_key = server_private_key.public_key()
    server_public_bytes = server_public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw
    )

    # Session storage for external API clients
    # key: session_token (string), value: shared_secret (bytes)
    api_sessions: Dict[str, bytes] = {}

    # ── Register the auth gate here (single source of truth = install_auth_gate),
    # after api_sessions exists so the gate can accept the legacy session_token path. Still
    # registered after CORSMiddleware (see above) so the gate is the outermost middleware.
    # _auth is also imported for the /ws/chat handler closure below.
    from agent_cascade import auth as _auth
    install_auth_gate(app, sessions=api_sessions)

    ws_connections: Set[WebSocket] = set()
    # Bounded queue to prevent stale event buildup during sustained streaming.
    # When full, the oldest pending stream_update is dropped (put_nowait raises QueueFull).
    # Non-stream events (state, done, dismissal) still get priority via regular put().
    # Increased from 32 to 128 to reduce dropped updates during heavy multi-agent activity.
    #
    # IMPORTANT: created lazily per event loop (see _get_send_queue below). asyncio.Queue
    # binds itself to the running loop at construction time, so creating it eagerly here
    # would bind it to whichever loop happens to be active when create_app() is called.
    # Under FastAPI TestClient each `with` block runs a *fresh* portal event loop, so an
    # eagerly-created queue becomes "bound to a different event loop" on the 2nd+ open and
    # _sender_loop then busy-spins forever (see [[api-testclient-send-queue-event-loop-hang]]).
    _send_queue: Optional[asyncio.Queue] = None

    def _get_send_queue(loop=None) -> asyncio.Queue:
        """Return the send queue bound to ``loop`` (or the running loop), creating it on demand.

        Keyed by event loop so a new TestClient portal (a fresh loop) gets its own queue instead of
        reusing one bound to a previous, now-dead loop — that stale binding made _sender_loop throw
        "Queue is bound to a different event loop" every iteration and busy-spin forever.

        ``loop`` may be passed explicitly (callers running on a worker thread have no running loop,
        so they pass the portal loop captured at request time). When omitted it falls back to the
        currently-running loop. A queue is created lazily against the first loop that requests one.
        """
        nonlocal _send_queue
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # No running loop (worker thread): reuse the most recently created queue.
                return _send_queue
        if _send_queue is None or getattr(_send_queue, '_loop', None) is not loop:
            _send_queue = asyncio.Queue(maxsize=128)
        return _send_queue

    def get_active_stack():
        if agent_pool and hasattr(agent_pool, 'active_stack'):
            return agent_pool.active_stack
        return []

    def get_approvals():
        om = getattr(agent_pool, 'operation_manager', None) if agent_pool else None
        if om is None:
            return []
        try:
            return om.list_pending_approvals()
        except Exception as e:
            logger.debug(f"Failed to list pending approvals (returning empty): {e}")
            return []

    async def _broadcast_state(ws_type: str = 'state', generating=None):
        """Broadcast a state update to all WebSocket clients.

        Consolidates the repeated pattern: await broadcast({'type': ..., **build_state(...)})

        Args:
            ws_type: WebSocket message type ('state' or 'done').
            generating: Override generating flag. None = read from session via _is_generating().
        """
        await broadcast({'type': ws_type, **build_state(generating=generating)})

    def _clear_caches_safely() -> None:
        """Clear performance caches with error suppression."""
        try:
            from agent_cascade.api_integration import _clear_performance_caches
            _clear_performance_caches()
        except Exception as e:
            logger.debug(f"Cache clearing failed (non-critical): {e}")

    def build_state(responses=None, generating=None):
        """Build a full state snapshot for the frontend.

        Delegates to build_state_from_pool which reads from pool.instances
        instead of session['history']. This is the unified single-source path.
        """
        instance_name = session['session_name']
        if generating is None:
            gen = _is_generating(session)
        else:
            gen = generating

        result = build_state_from_pool(
            pool=agent_pool,
            instance_name=instance_name,
            responses=responses,
            generating=gen,
        )

        # Inject current auto-security mode into the state so frontend can sync on connect.
        # The value is stored on app.current_auto_security and toggled via WS handler.
        if result is not None:
            result['auto-security'] = getattr(app, 'current_auto_security', DEFAULT_AUTO_SECURITY)
            # Carry the shared settings + endpoints revisions on every state frame so a
            # (re)connecting client can detect a settings_conflict / stale revision and
            # re-hydrate. `pool_settings` is already set by build_state_from_pool — do NOT
            # rebuild it here (avoid building the settings snapshot twice).
            result['settings_revision'] = _runtime_state.settings_revision
            result['endpoints_revision'] = _runtime_state.endpoints_revision

        # If unified build returned None (instance not yet created), return minimal state
        if result is None:
            agents_list = _build_agents_list(agent_pool) if agent_pool else []
            approvals = _get_approvals(agent_pool) if agent_pool else []
            stopped = agent_pool.stopped if agent_pool else False
            has_queued = agent_pool.has_messages(instance_name) if agent_pool else False

            # Get current model from the orchestrator agent (first in agents list)
            current_model = 'Unknown'
            if agents:
                orch = agents[0]
                if hasattr(orch, 'llm') and orch.llm:
                    current_model = getattr(orch.llm, 'model', 'Unknown')

            # Resolve max_tokens via shared helper (same logic as _get_max_tokens_for_instance)
            orch_inst = agent_pool.get_instance(instance_name) if agent_pool else None
            fallback_max_tokens = _resolve_max_tokens(agent_pool, orch_inst)

            # Get API router state
            api_router_state = {'endpoints': [], 'agent_priorities': {}}
            if agent_pool and hasattr(agent_pool, 'api_router') and agent_pool.api_router:
                try:
                    api_router_state = agent_pool.api_router.to_dict()
                except Exception as e:
                    logger.debug(f"API router state serialization failed (using empty): {e}")

            # Get default workspace
            default_workspace = str(DEFAULT_WORKSPACE)
            if agent_pool and hasattr(agent_pool, 'operation_manager') and agent_pool.operation_manager:
                default_workspace = str(agent_pool.operation_manager.base_dir)

            # Full settings snapshot for the minimal-state path (instance not yet created) too.
            from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot

            state = _minimal_state(instance_name, fallback_max_tokens, default_workspace,
                                   api_router_state, build_pool_settings_snapshot(agent_pool))
            state.update({
                'approvals': approvals,
                'generating': gen,
                'auto-security': getattr(app, 'current_auto_security', DEFAULT_AUTO_SECURITY),
                'agent_index': session.get('agent_index', 0),
                'has_queued_messages': has_queued,
                'queued_messages': agent_pool.get_queue_messages(instance_name) or [],
                'stopped': stopped,
                'paused': agent_pool.is_paused() if agent_pool else False,
                'agents': agents_list,
                'current_model': current_model,
            })
            return state

        return result

    # Monotonic timestamp of the last frame broadcast to clients (0.0 = never).
    # Drives the quiet-gate for _idle_status_loop.
    _last_broadcast_mono = 0.0

    async def broadcast(data):
        """Send JSON to all connected WebSocket clients.

        Sends to every client concurrently (asyncio.gather) with a per-send
        timeout so one slow/wedged client cannot stall the shared drain loop.
        Per-client FIFO ordering is preserved: each client gets exactly one send
        task per frame and _sender_loop processes frames serially — concurrency
        is only *across* clients, never within a single client's stream.

        Uses a snapshot (frozenset) of ws_connections to avoid RuntimeError from
        set-size-changed-during-iteration when a client disconnects mid-broadcast.
        Dead/slow connections are reaped *after* the gather (iterating results),
        never during, so no live send is disturbed.
        """
        nonlocal _last_broadcast_mono
        _last_broadcast_mono = time.monotonic()
        # Normalize set/frozenset/tuple values (e.g. a set-valued llm_cfg key) before
        # serializing: default=str alone would degrade them to the literal string
        # "frozenset({...})", which clients/re-parsers would misread. default=str is
        # kept only as a last resort for other exotic types.
        text = json.dumps(_json_safe(data), ensure_ascii=False, default=str)
        # Snapshot the set so concurrent add/discard from other coroutines
        # (e.g. a new client connecting) won't raise RuntimeError.
        snapshot = frozenset(ws_connections)

        async def _send_with_timeout(conn):
            """Send ``text`` to one client, bounded by WS_SEND_TIMEOUT.

            Returns ``(conn, None)`` on success or ``(conn, err)`` on any failure
            (TimeoutError, WebSocketException, ConnectionResetError, OSError, ...).
            A failing connection is best-effort closed so it is not left half-open.
            """
            try:
                await asyncio.wait_for(conn.send_text(text), timeout=WS_SEND_TIMEOUT)
                return conn, None
            except Exception as e:
                try:
                    await conn.close()
                except Exception:
                    pass
                return conn, e

        # return_exceptions=True keeps one failing client from cancelling the rest.
        results = await asyncio.gather(
            *[_send_with_timeout(c) for c in snapshot], return_exceptions=True
        )
        for result in results:
            # _send_with_timeout catches all exceptions internally and always
            # returns a (conn, err) tuple, so `result` is never a bare Exception.
            # The guard below is defensive: if it ever did surface, there'd be no
            # conn reference to discard anyway.
            if isinstance(result, Exception):
                continue
            conn, err = result
            if err is not None:
                logger.debug(f"WebSocket send failed, removing connection: {err}")
                ws_connections.discard(conn)

    # ── Idle status heartbeat ──────────────────────────────────

    def _build_status_frame() -> Dict[str, Any]:
        """Minimal authoritative liveness frame — no history, a few hundred bytes.

        Carries the session's `generating` flag plus per-instance activity so the
        client can repair a one-way `state.generating` latch after a missed `done`
        frame. See WS_IDLE_STATUS_* above.
        """
        frame: Dict[str, Any] = {'type': 'status', 'generating': _is_generating(session)}
        try:
            snapshot = build_instance_status_from_pool(agent_pool)
            if snapshot is not None:
                frame['instances'] = snapshot
        except Exception as e:
            # Leave `instances` out entirely: the client only heals when it can prove
            # no agent is active, so a missing map means "no heal this round".
            logger.debug(f"Idle status: instance snapshot failed (non-critical): {e}")
        return frame

    async def _idle_status_loop():
        """Push a `status` frame whenever the WebSocket has gone quiet.

        Routed through the shared send queue (not `broadcast` directly) so it is
        ordered behind any in-flight `done`/`stream_update` frames produced by the
        engine threads — the client must never see a stale status overtake a live frame.
        """
        while True:
            try:
                await asyncio.sleep(WS_IDLE_STATUS_TICK_SECS)
                if not should_push_idle_status(
                        now=time.monotonic(),
                        last_broadcast=_last_broadcast_mono,
                        connection_count=len(ws_connections)):
                    continue
                await _get_send_queue().put(_build_status_frame())
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Idle status frame failed (non-critical): {e}")

    async def _afk_nudge_loop():
        """Re-create the browser's AFK idle auto-reply catch-up.

        The on-run-end trigger (_afk_maybe_nudge in run_agent_thread's finally) only fires when a
        conversation ends. If the agent finishes a nudge's run and sits idle with the 5-minute
        cooldown not yet expired, nothing re-checks, so AFK silently stops (only one nudge). This
        loop re-runs the SAME _afk_maybe_nudge on a short tick so an idle AFK agent is re-nudged
        once the cooldown boundary is crossed — indefinitely, until AFK is off or the user resumes.
        Mirrors _idle_status_loop / _approval_loop.
        """
        loop = asyncio.get_running_loop()
        while True:
            try:
                await asyncio.sleep(AFK_NUDGE_TICK_SECS)
                _afk_maybe_nudge(session['session_name'], loop)
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001 - the loop must never die
                logger.debug(f"AFK idle nudge tick failed (non-critical): {e}")

    def _dna_cohort_dirs() -> tuple[str, str]:
        """Resolve (telemetry_dir, workspace_root) for the dna_cohort pipeline.
        Uses the running collector's log dir when present, else the configured
        workspace's telemetry subdir. Returns ('', '') when nothing is resolvable."""
        if agent_pool and getattr(agent_pool, 'telemetry', None):
            log_dir = str(getattr(agent_pool.telemetry, 'log_dir', '') or '')
            if log_dir:
                return log_dir, (os.path.dirname(log_dir.rstrip('\\/')) or log_dir)
        return (os.path.join(settings.DEFAULT_WORKSPACE, 'telemetry'),
                settings.DEFAULT_WORKSPACE)

    async def _dna_cohort_loop():
        """Periodic DNA-cohort accumulation pass.

        Settings-gated + default OFF (the loop idles when disabled), long-interval
        tick. Calls the pure sync core off the event loop via asyncio.to_thread so a
        blocking full-scan never stalls the loop. It only PREPARES (stages a
        human-approve cut on a CUT_CANDIDATE) — NEVER commits, reloads, or edits
        dna.py; the apply stays human-triggered. Re-reads the settings each tick so a
        live change takes effect without a restart. Single-flight guarded by the
        module-level dna_cohort._RUN_LOCK.
        """
        from . import dna_cohort
        while True:
            try:
                interval = settings.DNA_COHORT_INTERVAL_SECS
                if settings.DNA_COHORT_LOOP_ENABLED:
                    telemetry_dir, workspace_root = _dna_cohort_dirs()
                    if telemetry_dir:
                        await asyncio.to_thread(
                            dna_cohort.run_and_report, telemetry_dir,
                            workspace_root=workspace_root, stage_cut=True)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001 - the loop must never die
                logger.debug(f'dna_cohort loop tick failed (non-critical): {e}')

    async def _judge_guard_loop():
        """Periodic judge-guard measurement pass.

        Settings-gated + default OFF (the loop idles when disabled),
        long-interval tick. Calls the sync measurement off the event loop via
        asyncio.to_thread so the LLM-calling gold-set scan never stalls the
        loop. Re-reads the settings each tick so a live change takes effect
        without a restart. Single-flight guarded by judge_guard._GUARD_LOCK.
        """
        from . import judge_guard
        while True:
            try:
                interval = settings.JUDGE_GUARD_INTERVAL_SECS
                if settings.JUDGE_GUARD_LOOP_ENABLED:
                    telemetry_dir, _workspace_root = _dna_cohort_dirs()
                    if telemetry_dir:
                        await asyncio.to_thread(
                            judge_guard.run_judge_guard, telemetry_dir,
                            pool=agent_pool)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001 - the loop must never die
                logger.debug(f'judge guard loop tick failed (non-critical): {e}')

    # ── Agent execution thread ────────────────────────────────────────────

    def run_agent_thread(history_for_agent, agent_runner, gen_id, loop, target_instance_name=None):
        """
        Unified agent execution entry point. Delegates to run_agent_thread_unified
        which uses ExecutionEngine and pool.instances instead of session['history'].

        Signature:
          - history_for_agent → used to extract system message content (can be None if instance exists in pool)
          - agent_runner → not used (engine is stateless, reads from pool)
          - gen_id → tracked in session for stop detection
          - loop → asyncio event loop for send_queue
          - target_instance_name → override the target instance (for sub-agent routing, bug #42 fix)
        """
        with session_lock:
            session['generation_id'] = gen_id

        # Extract system message content for instance creation.
        # Priority: history_for_agent arg > existing pool instance > None
        system_message_content = None
        if history_for_agent and len(history_for_agent) > 0:
            first_msg = history_for_agent[0]
            if isinstance(first_msg, dict):
                if first_msg.get(ROLE) == SYSTEM:
                    system_message_content = str(first_msg.get(CONTENT, '') or '')
            elif hasattr(first_msg, 'role'):
                if getattr(first_msg, 'role', None) == SYSTEM:
                    system_message_content = str(getattr(first_msg, 'content', '') or '')

        # If no history provided but instance exists in pool, extract system message from it
        if system_message_content is None and agent_pool:
            target_inst_name = target_instance_name or session['session_name']
            inst = agent_pool.get_instance(target_inst_name)
            if inst:
                with inst._compression_lock:
                    if inst.conversation:
                        first_msg = inst.conversation[0]
                    else:
                        first_msg = None
                    if first_msg is not None and isinstance(first_msg, dict):
                        if first_msg.get(ROLE) == SYSTEM:
                            system_message_content = str(first_msg.get(CONTENT, '') or '')
                    elif first_msg is not None and hasattr(first_msg, 'role'):
                        if getattr(first_msg, 'role', None) == SYSTEM:
                            system_message_content = str(getattr(first_msg, 'content', '') or '')
        instance_name = target_instance_name or session['session_name']
        ui_cfg = copy.deepcopy(session.get('generate_cfg', {}))

        try:
            # Delegate to the unified execution thread (handles everything internally)
            run_agent_thread_unified(
                pool=agent_pool,
                instance_name=instance_name,
                system_message_content=system_message_content,
                ui_cfg=ui_cfg,
                send_queue=_get_send_queue(loop),
                loop=loop,
            )
        finally:
            # Reset session['generating'] only when this thread is still the active
            # generation; a superseded thread (e.g. parked by stack-swap / /quick)
            # must not clobber the incoming session's generating flag or fire hooks.
            with session_lock:
                is_current_gen = (session.get('generation_id') == gen_id)
                if is_current_gen:
                    session['generating'] = False
            if is_current_gen:
                try:
                    _retrigger_stranded_message(target_instance_name or session['session_name'], loop)
                except Exception as e:
                    logger.warning('[RETRIGGER] stranded-message hook failed for %s: %s',
                                   target_instance_name or session['session_name'], e)
                try:
                    _afk_maybe_nudge(target_instance_name or session['session_name'], loop)
                except Exception as e:
                    logger.warning('[AFK] idle auto-reply hook failed for %s: %s',
                                   target_instance_name or session['session_name'], e)

    def _retrigger_stranded_message(instance_name: str, loop) -> None:
        """Start a follow-up run for a user message stranded at run end.

        Mirrors the /api/message start path: atomic claim under `session_lock`, then a
        daemon thread running the normal `run_agent_thread` (so WS streaming, state frames
        and the run-end AFK hook behave exactly like a user-initiated run). The follow-up
        run drains the queue in its first `_pre_llm_checks`.
        """
        if agent_pool is None:
            return
        inst = agent_pool.get_instance(instance_name)
        if not should_retrigger_stranded(
                pool=agent_pool,
                instance=inst,
                generating=_is_generating(session),
                stop_requested=session.get('stop_requested', False),
                has_messages=agent_pool.has_messages(instance_name)):
            return
        with session_lock:
            # Re-check under the same lock the message handlers use so two starters cannot
            # both claim a run (a no-op run would spend a real LLM turn on no new input).
            if session.get('generating', False) or not agent_pool.has_messages(instance_name):
                return
            session['stop_requested'] = False
            session['generation_id'] += 1
            gen_id = session['generation_id']
            session['generating'] = True
        try:
            threading.Thread(
                target=run_agent_thread,
                args=(None, None, gen_id, loop, instance_name),
                name=f"stranded-retrigger-{instance_name}",
                daemon=True,
            ).start()
            logger.info('[RETRIGGER] follow-up run started for stranded message on %s', instance_name)
        except Exception as e:
            logger.error('[RETRIGGER] failed to start follow-up run for %s: %s', instance_name, e)
            _stop_generation(session)  # release the claim so the next message can start

    def _afk_maybe_nudge(instance_name: str, loop) -> None:
        """Idle AFK auto-reply (server-side; replaces browser checkAfkAutoReply/triggerAfkSend).

        Nested in create_app because it needs the local `session`/`agent_pool` and the
        nested run_agent_thread. Decision logic lives in the pure afk_should_nudge().
        """
        om = getattr(agent_pool, 'operation_manager', None) if agent_pool else None
        inst = agent_pool.get_instance(instance_name) if agent_pool else None
        if inst is None:
            return                                    # instance dismissed mid-run — do not resurrect it
        if not afk_should_nudge(agent_pool, om, instance_name=instance_name, instance=inst,
                                generating=_is_generating(session), now=time.monotonic()):
            return
        # Claim the cooldown BEFORE sending so two runs ending concurrently cannot both nudge.
        with agent_pool._afk_nudge_lock:
            if not afk_should_nudge(agent_pool, om, instance_name=instance_name, instance=inst,
                                    generating=_is_generating(session), now=time.monotonic()):
                return                                # lost the race — someone else claimed it
            agent_pool._afk_last_nudge_ts = time.monotonic()
        try:
            if _is_generating(session):
                raise RuntimeError('generation already started')  # a real run beat us to it
            if afk_nudge_mode(om) == AFK_MODE_ADMIN:
                # Admin review is a synchronous LLM call — it must never run on the event
                # loop (would freeze WS traffic) or the run-end thread. A daemon thread owns it.
                threading.Thread(
                    target=_afk_admin_nudge,
                    args=(instance_name, loop),
                    daemon=True,
                ).start()
                return
            agent_pool.enqueue_message(instance_name, _parse_multimodal_content(afk_idle_nudge_text(om)))
            gen_id = _start_generation(session)
            threading.Thread(
                target=run_agent_thread,
                args=(None, None, gen_id, loop, instance_name),
                daemon=True,
            ).start()
        except Exception as e:
            logger.warning('[AFK] idle auto-reply failed for %s: %s', instance_name, e)
            with agent_pool._afk_nudge_lock:
                agent_pool._afk_last_nudge_ts = 0.0   # release the claim so the next run-end retries

    def _afk_admin_build_prompt(instance_name: str):
        """Build the AFK-window prompt the Admin runs against. Returns None only when
        the Admin template is unavailable, signalling the caller to fall back to the
        basic nudge. Never raises."""
        from agent_cascade.prompts.dna import AFK_ADMIN_PROMPT
        from agent_cascade.child_runner import _last_step_hint, _resolve_child_log_path

        get_template = getattr(agent_pool, 'get_template', None)
        if get_template is None or get_template('Admin') is None:
            logger.warning('[AFK-ADMIN] Admin template unavailable — falling back to basic nudge')
            return None
        log_path, _is_exact = _resolve_child_log_path(agent_pool, instance_name)
        inst = agent_pool.get_instance(instance_name)
        last_step = _last_step_hint(getattr(inst, 'conversation', None), instance_name)
        return AFK_ADMIN_PROMPT.format(
            root_name=instance_name,
            log_path=log_path,
            last_step=last_step or '(no completed step recorded)',
            telemetry_hint=('use system_info with help="telemetry" for a live dump; '
                            'raw JSONL is available via the /api/telemetry endpoint'),
        )

    def _afk_admin_nudge(instance_name: str, loop) -> None:
        """Daemon-thread dispatcher for AFK admin mode: directly run the Admin (a
        session-continuing, read-only call_agent child) with the AFK prompt and post
        its TASK-only last message to the root's user queue — no root turn involved.

        Owns the _afk_admin_in_flight_ts lease (a self-expiring dispatch debounce) spanning
        the whole run. On any failure the deterministic basic-nudge text is posted instead.
        """
        def _afk_admin_save_state(pool, name):
            # Best-effort KV save (default set_label=True arms next-turn restore).
            # Swallow-and-continue: a save failure must never alter the nudge path.
            # Guarded by get_instance so a dismissed instance is never saved.
            try:
                from agent_cascade.state_ops import save_instance_state
                inst = pool.get_instance(name)
                if inst:
                    save_instance_state(inst)
            except Exception as e:
                logger.warning('[AFK-ADMIN] state save failed for %s: %s', name, e)

        agent_pool._afk_admin_in_flight_ts = time.monotonic()
        enqueued = False
        try:
            afk_prompt = _afk_admin_build_prompt(instance_name)
            text = None
            if afk_prompt is None:
                # Admin template unavailable — deterministic basic-nudge fallback.
                if agent_pool.get_instance(instance_name) is None:
                    return  # instance dismissed while building the prompt
                text = afk_idle_nudge_text(getattr(agent_pool, 'operation_manager', None))
            else:
                try:
                    from agent_cascade.engine.core import ExecutionEngine
                    from agent_cascade.child_runner import run_child_core
                    from agent_cascade.settings import AFK_ADMIN_INSTANCE_NAME

                    # Save the root's KV while it is still resident, BEFORE the
                    # child dispatch evicts it (root is idle/off-turn here, so no
                    # sleep/wake idle save fires). Own try/except inside the
                    # helper: a bare save raise here would hit the else-branch
                    # except below and post the basic nudge without running
                    # the child. No save on the afk_prompt-is-None path above.
                    _afk_admin_save_state(agent_pool, instance_name)

                    engine = ExecutionEngine(agent_pool)  # R1: fresh engine per dispatch
                    engine._is_advisor_run = True          # R2: exempt from run-generation supersede
                    result = run_child_core(
                        engine=engine, pool=agent_pool,
                        agent_class='Admin', instance_name=AFK_ADMIN_INSTANCE_NAME,
                        args={'task': afk_prompt, 'load_skill': 'NONE'},
                        caller_name=instance_name,
                        child_depth=1,
                        force_fresh=False,
                        prefix='Agent',
                        extract_task=True,
                    )
                    # Save child's state so its KV can be restored on the next AFK
                    # window (state save/restore flow step 4; mirrors the call_agent
                    # tool's save in tool_dispatcher — this direct run_child_core
                    # dispatch bypasses it, and engine.run() saves nothing on normal
                    # exit). Best-effort: a save failure must never alter the nudge
                    # path below.
                    _afk_admin_save_state(agent_pool, AFK_ADMIN_INSTANCE_NAME)
                    candidate = (result or '').strip()
                    if not candidate:
                        text = afk_idle_nudge_text(getattr(agent_pool, 'operation_manager', None))
                    else:
                        # Wrap the task as a normal call_agent task so the
                        # "Context: This is a message from AFK_Admin." prefix survives
                        # compression (the is_supervisor_task_message convention).
                        text = (f'Context: This is a message from {AFK_ADMIN_INSTANCE_NAME}.\n\n'
                                f'Task: {candidate}\n\nPlease help with this task.')
                except Exception as e:
                    logger.warning('[AFK-ADMIN] direct run failed for %s: %s', instance_name, e)
                    text = afk_idle_nudge_text(getattr(agent_pool, 'operation_manager', None))

            # A real run may have started while the Admin was running; never interrupt it.
            if _is_generating(session):
                return
            if agent_pool.get_instance(instance_name) is None:
                return  # instance dismissed while the Admin was running
            agent_pool.enqueue_message(instance_name, _parse_multimodal_content(text))
            enqueued = True  # claim KEPT on _start_generation failure (no double-enqueue)
            gen_id = _start_generation(session)
            threading.Thread(
                target=run_agent_thread,
                args=(None, None, gen_id, loop, instance_name),
                daemon=True,
            ).start()
        except Exception as e:
            logger.warning('[AFK-ADMIN] nudge failed for %s: %s', instance_name, e)
        finally:
            agent_pool._afk_admin_in_flight_ts = 0.0
            if not enqueued:
                with agent_pool._afk_nudge_lock:
                    agent_pool._afk_last_nudge_ts = 0.0  # release the claim so the next tick retries


    # ── Background tasks ──────────────────────────────────────────────────

    async def _sender_loop():
        """Global loop: reads from send_queue → broadcasts to all clients."""
        send_queue = _get_send_queue()
        while True:
            try:
                data = await send_queue.get()
                # Handle dismissal signal: build full state and broadcast (real-time tab removal)
                if data.get('type') == 'dismissal':
                    try:
                        await _broadcast_state()
                    except Exception as e:
                        logger.error(f"Failed to build state for dismissal broadcast: {e}")
                else:
                    await broadcast(data)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Sender loop iteration failed (continuing): {e}")

    async def _approval_loop():
        """Poll for pending approvals and push to clients."""
        known_ids: Set[str] = set()
        seen_ids: Set[str] = set()  # Cumulative set of all IDs we've ever seen
        auto_checked: Set[str] = set()  # Approvals already handed to the advisor
        while True:
            try:
                await asyncio.sleep(0.3)
                pending = get_approvals()
                current_ids = {a['request_id'] for a in pending}
                new_seen = current_ids - seen_ids
                resolved_ids = known_ids - current_ids  # IDs that were known but now gone
                if new_seen or resolved_ids:
                    seen_ids.update(current_ids)
                    known_ids = current_ids.copy()
                    await broadcast({'type': 'approvals', 'approvals': pending})

                # Auto-Ask Security must not depend on a browser tab. The Web UI's
                # renderApprovals() loop was the only sender of `ask_security`; headless /
                # Telegram-only runs had no tab, so approvals sat until the timeout. Drive the
                # same handler server-side. Duplicate checks (when a tab IS open) are rejected
                # by SecurityAdvisorHandler's active-check guard.
                if pending:
                    try:
                        from agent_cascade.security_handler import auto_start_pending_security_checks
                        await auto_start_pending_security_checks(
                            agent_pool, session, app, _get_send_queue(), pending, auto_checked)
                    except Exception as e:
                        logger.debug(f"Headless security auto-ask failed (continuing): {e}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Approval loop iteration failed (continuing): {e}")

    # ── E2E Encrypted REST API ────────────────────────────────────────────

    @app.get('/api/keys')
    async def api_get_keys():
        """Returns the server's X25519 public key (Base64)."""
        return {
            'public_key': base64.b64encode(server_public_bytes).decode('utf-8'),
            'algorithm': 'X25519'
        }

    @app.get('/api/health')
    async def api_health():
        """Liveness probe: no credential, no session. For mesh/proxy
        health checks and the operator to confirm the server is up without authenticating."""
        return {'status': 'ok'}

    @app.post('/api/handshake')
    async def api_handshake(data: dict):
        """
        Performs X25519 handshake.
        Client sends its public_key, server returns a session_token.
        """
        client_pub_b64 = data.get('public_key')
        if not client_pub_b64:
            return JSONResponse(status_code=400, content={'message': 'Missing public_key'})

        try:
            client_pub_bytes = base64.b64decode(client_pub_b64)
            client_public_key = x25519.X25519PublicKey.from_public_bytes(client_pub_bytes)

            # Derive shared secret
            shared_secret = server_private_key.exchange(client_public_key)

            # Generate a session token
            import secrets
            token = secrets.token_hex(16)
            api_sessions[token] = shared_secret

            return {'session_token': token}
        except Exception as e:
            return JSONResponse(status_code=400, content={'message': f"Handshake failed: {str(e)}"})

    @app.post('/api/message')
    async def api_inject_message(data: dict):
        """
        Inject an E2E encrypted message into an agent's queue.
        Payload must be AES-GCM encrypted using the shared secret.
        """
        token = data.get('session_token')
        encrypted_b64 = data.get('payload')
        nonce_b64 = data.get('nonce')

        if not all([token, encrypted_b64, nonce_b64]):
            return JSONResponse(status_code=400, content={'message': 'Missing token, payload, or nonce'})

        shared_secret = api_sessions.get(token)
        if not shared_secret:
            return JSONResponse(status_code=401, content={'message': 'Invalid or expired session token'})

        try:
            # Decrypt payload
            nonce = base64.b64decode(nonce_b64)
            ciphertext = base64.b64decode(encrypted_b64)

            aesgcm = AESGCM(shared_secret)
            decrypted_bytes = aesgcm.decrypt(nonce, ciphertext, None)
            payload = json.loads(decrypted_bytes.decode('utf-8'))

            target = payload.get('target') or session.get('session_name', DEFAULT_SESSION_NAME)
            text = payload.get('text', '').strip()

            if not text:
                return JSONResponse(status_code=400, content={'message': 'Empty message text'})

            if agent_pool:
                parsed_content = _parse_multimodal_content(text)
                enqueue_steering_message(
                    agent_pool, target, parsed_content,
                    sender='user', sender_kind=SENDER_KIND_USER)

                # Start generation thread (same as WebSocket 'message' handler).
                # Only start if not already generating to avoid overlapping runs.
                with session_lock:
                    should_start = not session.get('generating', False)
                    if should_start:
                        session['stop_requested'] = False
                        session['generation_id'] += 1
                        gen_id = session['generation_id']
                        session['generating'] = True

                if should_start:
                    try:
                        agent_runner = agents[0] if agents else None
                        loop = asyncio.get_running_loop()
                        thread = threading.Thread(
                            target=run_agent_thread,
                            args=(None, agent_runner, gen_id, loop, target),
                            daemon=True,
                        )
                        thread.start()
                    except Exception as e:
                        logger.error(f"Failed to start generation thread for {target}: {e}")

                return {'status': 'success', 'queued': True, 'target': target}
            else:
                return JSONResponse(status_code=503, content={'message': 'Agent pool not initialized'})

        except Exception as e:
            return JSONResponse(status_code=400, content={'message': f"Decryption failed: {str(e)}"})

    @app.get('/api/status')
    async def api_get_status(token: str = None):
        """Returns the current state of the agents."""
        # Local imports keep module import graph light and avoid any circular risk.
        from agent_cascade.agent_instance import ACTIVE_STATES, AgentState
        from agent_cascade.settings import (DEFAULT_MAX_TURNS, EFFORT_LEVEL_DEFAULT,
                                            effective_turn_cap, normalize_effort_level)
        from agent_cascade.utils.utils import get_history_stats

        if not token or token not in api_sessions:
             return JSONResponse(status_code=401, content={'message': 'Invalid session token'})

        # Protect session reads with session_lock to prevent race condition
        with session_lock:
            gen = session['generating']
            sess_name = session['session_name']

        # ── Live per-instance snapshot for /status (additive `active_instances` field) ──
        # Only non-idle (ACTIVE_STATES) instances are surfaced. Reads are taken under each
        # instance's _state_lock; the dict is snapshotted first because pool.instances is
        # mutated in-place by create/remove without a lock.
        active_instances: list[dict] = []
        if agent_pool is not None:
            try:
                snapshot = list(agent_pool.instances.items())   # name -> AgentInstance (atomic-ish)
            except RuntimeError:
                snapshot = []                                   # dict resized mid-copy; harmless empty pass

            # Displayed turn cap mirrors the enforcement clamp (run_loop._effort_max_turns ->
            # effective_turn_cap): at low/med/high effort the notch caps the shown number so the
            # UI/Telegram does not read "N/250" when the run will actually stop at the notch.
            # 'ultra' (and a non-str/unset pool setting) passes the raw value through unchanged.
            _pool_settings = getattr(agent_pool, 'settings', None)
            _effort_level = normalize_effort_level(
                getattr(_pool_settings, 'effort_level', EFFORT_LEVEL_DEFAULT)
                if _pool_settings else EFFORT_LEVEL_DEFAULT)

            for name, inst in snapshot:
                if getattr(inst, 'state', None) not in ACTIVE_STATES:
                    continue
                with inst._state_lock:                          # consistent single-view read
                    current_turn = int(getattr(inst, '_current_turn', 0) or 0)
                    effective_max = getattr(inst, 'max_turns', None) or DEFAULT_MAX_TURNS
                    agent_class = getattr(inst, 'agent_class', '') or ''
                    conv = list(inst.conversation)              # snapshot list under the lock

                try:
                    # Count over the LLM working set (slice_history_for_llm), not the raw
                    # conversation superset: the user-facing counter must match the
                    # context the model actually sees. Slice runs on the lock-held snapshot copy.
                    stats = get_history_stats(agent_pool.slice_history_for_llm(conv))
                except Exception:
                    stats = {'tokens': 0, 'words': 0}

                # Context usage includes the serialized tool schemas sent with every call
                # — they are not in the message list.
                schema_tokens = 0
                try:
                    from agent_cascade.engine.helpers import estimate_instance_tool_schema_tokens
                    schema_tokens = estimate_instance_tool_schema_tokens(inst, agent_pool)
                except Exception:
                    schema_tokens = 0

                active_instances.append({
                    'name': name,
                    'agent_class': agent_class,
                    'state': (getattr(inst, 'state', None) or AgentState.IDLE).name,  # "RUNNING" etc.
                    'turn': current_turn,
                    'max_turns': effective_turn_cap(effective_max, _effort_level),
                    'tokens': int(stats.get('tokens', 0)) + int(schema_tokens),
                    'words': int(stats.get('words', 0)),
                })

        return {
            'generating': gen,
            'active_agent': sess_name,
            'agents': agent_pool.list_agents() if agent_pool else [],
            'active_instances': active_instances,  # NEW: non-idle instances with turns + context usage
            'active_stack': get_active_stack(),
            'instance_halted': agent_pool.is_instance_halted(sess_name) if (agent_pool and hasattr(agent_pool, 'is_instance_halted')) else False,
            # Pending approvals so a token-auth client (e.g. the Telegram bridge) can read
            # request_ids securely over loopback to drive approve/reject. Empty list when
            # there is no operation manager or nothing pending.
            'pending_approvals': get_approvals(),
        }

    # ── REST endpoints ────────────────────────────────────────────────────

    @app.get('/api/agents')
    async def api_list_agents():
        return [
            {
                'name': getattr(a, 'name', f'Agent-{i}'),
                'index': i,
                'description': getattr(a, 'description', ''),
                # Use _get_active_functions() to respect disabled_tools configuration (including live pool config)
                'tools': [f['name'] for f in a._get_active_functions(pool=agent_pool)] if hasattr(a, '_get_active_functions') else [],
            }
            for i, a in enumerate(agents)
        ]

    # ── Skill invalidation endpoints (feature: skill_invalidation) ──

    app.include_router(build_skills_router(agent_pool))
    app.include_router(build_stacks_router(agent_pool))
    app.include_router(build_jobs_router(agent_pool, _get_send_queue))

    @app.get('/api/state')
    async def api_get_state():
        try:
            return build_state()
        except Exception as e:
            logger.warning('State build failed: %s', e, exc_info=True)
            return _minimal_state()

    @app.get('/api/settings')
    async def api_get_settings():
        """Return the current settings snapshot with a monotonically increasing revision.

        The ``settings`` payload is the registry-driven pool-settings snapshot (every
        broadcast key). ``revision`` bumps on each persisted save so pollers can detect
        changes without diffing the whole payload. Sensitive keys (api_key) are excluded.
        """
        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
        from agent_cascade.settings_registry import strip_sensitive
        snapshot: dict = {}
        if agent_pool is not None:
            try:
                snapshot = build_pool_settings_snapshot(agent_pool)
            except Exception as e:
                logger.warning('Settings snapshot build failed: %s', e)
        # Sensitive keys are gated by the registry (spec.sensitive), so the endpoint
        # stays correct even if a sensitive key ever becomes broadcastable.
        snapshot = strip_sensitive(snapshot)
        return {
            'revision': _runtime_state.settings_revision,
            'settings': snapshot,
        }

    @app.patch('/api/settings')
    async def api_patch_settings(data: dict = None):
        """Apply a per-key settings delta (same pipeline as the 'update_settings' WS message).

        Body: ``{"base_revision": N, "changes": {key: value, ...}}`` (or just ``{key: value}``
        for a bare delta). Each key is validated against the registry (unknown key / type /
        enum violation → rejected per-key); accepted keys apply to live state, each touched
        bucket persists once, and the shared revision bumps. Returns
        ``{"revision", "applied", "rejected"}``. A stale ``base_revision`` is logged but does
        not reject the batch.
        """
        from agent_cascade.settings_delta import apply_settings_changes, log_stale_revision

        payload = data or {}
        if isinstance(payload.get('changes'), dict):
            base_revision = payload.get('base_revision')
            changes = payload['changes']
        else:
            # Bare-delta convenience: the body itself is the {key: value} map.
            base_revision = payload.get('base_revision')
            changes = {k: v for k, v in payload.items() if k not in ('base_revision', 'changes')}

        log_stale_revision(base_revision, _runtime_state.settings_revision, 'PATCH /api/settings')

        applied, rejected, _changes_out, revision = await apply_settings_changes(
            agent_pool, agents, changes, session=session)
        if applied:
            logger.info('[PATCH /api/settings] applied %d key(s): %s (revision=%d)',
                        len(applied), applied, revision)
            await _broadcast_state()
        return {'revision': revision, 'applied': applied, 'rejected': rejected}

    @app.post('/api/reset')
    async def api_reset():
        # Clear pool instance conversation (unified path)
        if agent_pool:
            inst = agent_pool.get_instance(session['session_name'])
            if inst is not None:
                inst.reset_conversation()  # PR3: centralized API handles full reset with cache sync
                # Create a new logger session so messages go to a new JSONL file (Fix: New Session was appending to old logs)
                try:
                    agent_pool._logger.create_new_session(
                        session['session_name'], inst.agent_class
                    )
                except Exception as e:
                    logger.debug(f"Logger reset during new session failed (non-critical): {e}")

        # No need to clear session['history'] — pool is the source of truth
        _clear_caches_safely()

        # Wrap session state modifications with session_lock to prevent race condition
        with session_lock:
            session['generating'] = False
            session['generation_id'] += 1

        if agent_pool:
            agent_pool.reset()
        await _broadcast_state('done')
        return {'status': 'ok'}

    @app.post('/api/approve/{request_id}')
    async def api_approve(request_id: str, token: str = None):
        if not token or token not in api_sessions:
            return _invalid_token_response()
        if agent_pool and hasattr(agent_pool, 'operation_manager'):
            result = agent_pool.operation_manager.user_approve(request_id)
            return {'status': 'ok', 'result': result}
        return {'status': 'error', 'message': 'No operation manager'}

    @app.post('/api/reject/{request_id}')
    async def api_reject(request_id: str, reason: str = 'Rejected by user', token: str = None):
        if not token or token not in api_sessions:
            return _invalid_token_response()
        if agent_pool and hasattr(agent_pool, 'operation_manager'):
            result = agent_pool.operation_manager.user_reject(request_id, reason)
            return {'status': 'ok', 'result': result}
        return {'status': 'error', 'message': 'No operation manager'}

    @app.post('/api/resume_all')
    async def api_resume_all():
        """Resume all paused agent instances (global resume)."""
        if agent_pool:
            agent_pool.resume()  # clear global pause flag — agents wake naturally from sleep loop
            return {'status': 'ok', 'message': 'All instances resumed'}
        return {'status': 'error', 'message': 'Agent pool not available'}

    # ── Authenticated command endpoints (Telegram bridge) ──────────
    # Each is a thin wrapper reusing an existing internal path. All are gated by the
    # session_token (same check as GET /api/status). approve/reject were formerly
    # open; they are gated here too, so there is no open
    # pattern left to replicate. Shared stop/auto-security logic lives in
    # ws_handlers.WsMessageHandler so the WS and REST paths cannot drift.

    def _invalid_token_response():
        return JSONResponse(status_code=401, content={'message': 'Invalid session token'})

    @app.post('/api/stop')
    async def api_stop(token: str = None):
        """Stop all streaming and set active agents to IDLE (mirrors WS 'stop')."""
        if not token or token not in api_sessions:
            return _invalid_token_response()
        WsMessageHandler.do_stop(session, session_lock, agent_pool)
        await _broadcast_state('done')
        return {'status': 'ok'}

    @app.post('/api/state/save')
    async def api_state_save(token: str = None, data: dict = None):
        """Manually save KV state for an instance (mirrors WS 'kv_state' save)."""
        if not token or token not in api_sessions:
            return _invalid_token_response()
        instance_name = (data or {}).get('instance_name') or session['session_name']
        result = await asyncio.to_thread(
            WsMessageHandler.do_save_kv, agent_pool, instance_name)
        if result.get('status') == 'ok':
            await _broadcast_state()
        return result

    @app.post('/api/state/load')
    async def api_state_load(token: str = None, data: dict = None):
        """Manually load KV state for an instance (mirrors WS 'kv_state' load)."""
        if not token or token not in api_sessions:
            return _invalid_token_response()
        instance_name = (data or {}).get('instance_name') or session['session_name']
        result = await asyncio.to_thread(
            WsMessageHandler.do_load_kv, agent_pool, instance_name)
        if result.get('status') == 'ok':
            await _broadcast_state()
        return result

    @app.post('/api/restart')
    async def api_restart(token: str = None):
        """Restart the AC server process (shared helper with the WS restart path).

        Destructive — strictly gated by session_token.
        """
        if not token or token not in api_sessions:
            return _invalid_token_response()

        from agent_cascade.server_restart import restart_server_process

        logger.warning('Server restart requested via REST /api/restart')
        # Notify connected clients before the process exits so they can reconnect.
        try:
            await broadcast({'type': 'error', 'message': 'Server is restarting... Please wait.'})
        except Exception as e:
            # Warning (not debug): operators should notice if clients fail to get the notice.
            logger.warning(f"Restart notice broadcast failed (non-critical): {e}")

        if settings.ENABLE_STACK_SWAP and settings.SNAPSHOT_AUTOSAVE_ENABLED and agent_pool:
            try:
                from agent_cascade import snapshot
                await asyncio.to_thread(snapshot.snapshot_stack, agent_pool, trigger='restart')
            except Exception as e:
                logger.warning('[STACK_SWAP] restart autosave failed (non-fatal): %s', e)

        # os.execl replaces the process image (no SIGTERM/atexit/finally),
        # so the graceful-shutdown telemetry checkpoint never fires here. Flush the live
        # aggregates to a final checkpoint while they are still in RAM. Guarded so a
        # missing pool can't block the restart; write_checkpoint is best-effort.
        _telemetry = getattr(agent_pool, 'telemetry', None)
        restart_server_process(
            before_reexec=_telemetry.write_checkpoint if _telemetry is not None else None,
        )

    @app.post('/api/auto_security')
    async def api_set_auto_security(token: str = None, data: dict = None):
        """Toggle Auto-Ask Security mode (mirrors WS 'set_auto_security')."""
        if not token or token not in api_sessions:
            return _invalid_token_response()
        enabled = bool((data or {}).get('enabled', False))
        # Call the state setter directly (pool wraps it with persistence)
        if agent_pool:
            agent_pool.set_auto_security(enabled)
        else:
            _runtime_state.set_auto_security(enabled)
        await _broadcast_state()
        return {'status': 'ok', 'auto_security': enabled}

    @app.post('/api/afk')
    async def api_set_afk(token: str = None, data: dict = None):
        """Toggle the server-backed AFK flag (shared with WS 'set_afk').

        Semantics: ``enabled=true`` means pending approvals are auto-rejected at registration
        AND an idle auto-reply nudge is sent when the agent goes idle; ``enabled=false`` turns
        both off. Persists to pool_settings.json so it survives restart. The optional
        ``message`` sets the custom nudge/reject text; when absent the stored message is left
        untouched (so a toggle-only caller like Telegram cannot clobber a UI-set message).

        ``timeout_seconds`` is no longer accepted: the time-based "Enable Approval Timeout"
        feature is separate and driven solely by its own UI controls. A legacy client sending
        it degrades to a plain on/off toggle instead of erroring.

        The optional ``mode`` ('basic' | 'admin') selects the idle-nudge behavior; when
        absent the stored mode is left untouched (same preservation rule as ``message``).
        """
        if not token or token not in api_sessions:
            return _invalid_token_response()

        om = getattr(agent_pool, 'operation_manager', None) if agent_pool else None
        if om is None:
            return JSONResponse(status_code=503, content={'message': 'No operation manager'})

        payload = data or {}
        if payload.get('timeout_seconds') is not None:
            logger.debug('[AFK] /api/afk timeout_seconds ignored — approval timeout is a separate feature')

        WsMessageHandler.apply_afk(
            agent_pool, bool(payload.get('enabled', False)),
            payload.get('message'), payload.get('mode'))

        # Read live state for the response (not the OM instance)
        await _broadcast_state()
        return {
            'status': 'ok',
            'enabled': _runtime_state.afk_enabled,
            'message': _runtime_state.afk_message,
            'mode': _runtime_state.afk_mode,
        }

    @app.post('/api/session/restore')
    async def api_restore_session(token: str = None, data: dict = None):
        """Restore a named session from its log (mirrors WS 'load_session')."""
        if not token or token not in api_sessions:
            return _invalid_token_response()

        name = ((data or {}).get('name') or '').strip()
        if not name:
            return JSONResponse(status_code=400, content={'message': 'Missing session name'})
        if not agent_pool:
            return JSONResponse(status_code=503, content={'message': 'Agent pool not available'})

        # Resolve the newest log for this name (same listing used by GET /api/sessions).
        from agent_cascade.instance_id import get_session_log_dir
        log_dir = get_session_log_dir(agent_pool)
        sessions = await asyncio.to_thread(_scan_sessions_sync, log_dir)
        matches = [s for s in sessions if s.get('name') == name
                   or (settings.ENABLE_STACK_SWAP and s.get('instance_name') == name)]
        if not matches:
            return JSONResponse(status_code=404, content={'message': f"No session found with name '{name}'"})
        path = matches[0]['path']  # _scan_sessions_sync sorts newest-first
        _ensure_session_file_for_log(path, log_dir)

        mode = ((data or {}).get('mode') or 'replace').strip().lower()
        if not settings.ENABLE_STACK_SWAP and mode == 'new_stack':
            mode = 'replace'

        if mode == 'new_stack' and settings.ENABLE_STACK_SWAP:
            from agent_cascade import snapshot
            if agent_pool.instances:
                await asyncio.to_thread(snapshot.park_active_stack, agent_pool, trigger='import')

        from agent_cascade.agent_identity import disambiguate_instance_name
        target_inst = name
        clear_sub = True
        caller_name = None

        if mode == 'add':
            clear_sub = False
            caller_name = session.get('session_name')
            # Add-mode clones an existing session as a new live stack; always take a
            # fresh numeric suffix so it never clobbers the stack it was cloned from.
            target_inst = disambiguate_instance_name(
                name, agent_pool.instances, force_suffix=True)

        # Load via the pool's standardized path (mirrors handle_load_session).
        status = agent_pool.load_session_from_log(
            path, target_instance=target_inst, clear_sub_agents_before_load=clear_sub,
            caller_name=caller_name)
        if isinstance(status, str) and status.startswith('Error'):
            return JSONResponse(status_code=400, content={'message': status})

        # The load path may resolve a display name back to its persisted stamped
        # identity; routing must use that canonical identity.
        instance_name = target_inst
        roots = [inst_name for inst_name, inst in agent_pool.instances.items()
                 if getattr(inst, 'parent_instance', None) is None]
        if target_inst in roots:
            instance_name = target_inst
        elif roots:
            instance_name = roots[0]

        # Mirror WS handle_load_session exactly (_stop_generation + _signal_stop):
        # set generating=False and stop_requested=True, but do NOT bump generation_id.
        if mode != 'add':
            with session_lock:
                session['session_name'] = instance_name
                session['generating'] = False
                session['stop_requested'] = True
            if settings.ENABLE_STACK_SWAP:
                from agent_cascade.session_state_store import save_session_name
                from agent_cascade import snapshot
                save_session_name(strip_birth_stamp(instance_name))
                snapshot.register_active_stack(instance_name)
                # Mirror WS handle_load_session (BUG_0388): register is telemetry-blind,
                # so re-point the collector at the loaded root or this session's turns
                # bleed into the outgoing stack's telemetry file until a restart.
                snapshot.attach_active_stack_telemetry(agent_pool, instance_name)
        else:
            with session_lock:
                session['generating'] = False
                session['stop_requested'] = True

        if agent_pool.stopped:
            agent_pool.stopped = False
        _clear_caches_safely()
        await _broadcast_state()
        response = {'status': 'ok',
                    'session_name': strip_birth_stamp(instance_name) if settings.ENABLE_STACK_SWAP else instance_name}
        if settings.ENABLE_STACK_SWAP:
            response['instance_name'] = instance_name
            from agent_cascade.session_state_store import load_active_stack_id
            response['active_stack_id'] = load_active_stack_id() or None
        return response

    @app.get('/api/logs/search')
    async def api_logs_search(q: str, source: str = None, instance: str = None,
                              role: str = None, limit: int = 20,
                              index_fully: bool = False):
        """FTS5 full-text search across session logs + memory/skill knowledge.

        Gated on ``PoolSettings.enable_log_index`` (409 when off) and on the
        interpreter's FTS5 support (503 when the module is missing). Builds the
        index incrementally, then runs the query in a worker thread (blocking
        SQLite). An index-build or query failure surfaces as 400.

        ``index_fully`` (default False) mirrors the ``read_logs`` tool param: when
        true, drains the unindexed remainder (bounded incremental passes) for this
        query before searching. The response carries an additive ``coverage`` object
        (indexed/total/pct per corpus + ``last_indexed``) or null.
        """
        import sqlite3

        from agent_cascade.instance_id import get_session_log_dir
        from agent_cascade.log_index import (
            FTS5_UNAVAILABLE_MSG, INDEX_DISABLED_MSG, SearchError, asdict,
            coverage_facts, drain_index_to_completion, index_path_for,
            is_fts5_available, resolve_skill_root, resolve_vault_roots,
            search_all, update_index,
        )

        if not getattr(getattr(agent_pool, 'settings', None), 'enable_log_index', PoolSettings.enable_log_index):
            return JSONResponse(status_code=409, content={'error': INDEX_DISABLED_MSG})

        if not is_fts5_available():
            return JSONResponse(status_code=503, content={'error': FTS5_UNAVAILABLE_MSG})

        def _run():
            log_dir = get_session_log_dir(agent_pool)
            # Skip the (potentially large) knowledge scan when only logs are
            # requested — mirrors the read_logs tool path.
            settings = getattr(agent_pool, 'settings', None)
            # Shared by the initial pass and any index_fully drain passes so both
            # scan exactly the same corpora with the same retention config.
            update_kwargs = dict(
                vault_roots=resolve_vault_roots(agent_pool),
                skill_root=resolve_skill_root(agent_pool),
                include_knowledge=(source != 'log'),
                # Retention (BUG_0470): mirror the read_logs tool path; default if
                # the attribute is absent so a stub pool in tests uses defaults.
                prune_dead_files=getattr(settings, 'log_index_prune_dead_files', PoolSettings.log_index_prune_dead_files),
                max_db_mb=getattr(settings, 'log_index_max_db_mb', PoolSettings.log_index_max_db_mb),
            )
            idx_result = update_index(log_dir, **update_kwargs)
            # Opt-in (BUG_0679): drain the unindexed remainder for this query only,
            # bounded incremental passes (never a full rebuild), before the search.
            if index_fully:
                idx_result = drain_index_to_completion(
                    idx_result, log_dir, update_fn=update_index, **update_kwargs)
            hits = [asdict(h) for h in search_all(
                index_path_for(log_dir), q, source=source, instance=instance,
                role=role, limit=limit)]
            return hits, coverage_facts(idx_result)

        try:
            hits, coverage = await asyncio.to_thread(_run)
        except (SearchError, OSError, sqlite3.DatabaseError) as e:
            return JSONResponse(status_code=400, content={'message': f'search failed: {e}'})

        return {'query': q, 'count': len(hits), 'hits': hits, 'coverage': coverage}

    # ── File/session-IO routes (see build_files_router) ────────────────────
    app.include_router(build_files_router(agent_pool))

    @app.get('/api/telemetry')
    async def api_telemetry():
        """Return session telemetry summary and per-config comparison data."""
        if not (agent_pool and hasattr(agent_pool, 'telemetry') and agent_pool.telemetry):
            return {'session': {}, 'configs': [], 'agent_classes': [], 'skills': [],
                    'skill_cache': {}, 'recent_events': [],
                    'hints': {'hint_stats': {}, 'skill_table': [], 'ledger_source': {}},
                    'evolution': _empty_skill_evolution_slice()}
        sess_summary = agent_pool.telemetry.get_session_summary()
        # The "hints" slice — read-only aggregation, no new counters, no schema
        # change. hint_stats = the hint subset of get_session_summary(); skill_table =
        # per-skill {skill, hinted, total_loads, hint_loaded, action_rate} from
        # skill_manager.get_metrics(), EXCLUDING the synthetic 'self-augmentation'
        # entry, sorted by hinted desc.
        # SCOPING (BUG_0616): 'hinted' and 'total_loads' are both DURABLE-ledger
        # counters (skills-metrics.json), NOT session-scoped — the "Most-missed"
        # ranking is over the durable ledger, so a high-total-load skill is never
        # misread as clutter. 'total_loads' is a SUPERSET of runtime load_skill
        # (also counts init-time AUTO/advisor/explicit loads), so
        # action_rate=total_loads/hinted is an approximation of hint effectiveness,
        # not a strict per-hint hit rate. Best-effort: any hiccup degrades to empty
        # so the panel never blanks.
        hint_stats = {k: sess_summary.get(k) for k in (
            'total_hints_posted', 'hint_memory_entries', 'hint_skill_entries',
            'total_hint_chars', 'total_memories_actioned', 'memory_action_rate',
        )}
        skill_table: list = []
        evo_slice = _empty_skill_evolution_slice()
        ledger_source: dict = {}  # BUG_0647 ledger provenance; always present in the payload
        try:
            sm = getattr(agent_pool, 'skill_manager', None)
            ledger_source = sm.metrics_source() if hasattr(sm, 'metrics_source') else {}
            if sm is not None and hasattr(sm, 'get_metrics'):
                metrics = sm.get_metrics()
                # BUG_0617: session-scoped, hint-attributed loads (this session only) ride
                # alongside the durable columns; sess_summary is in scope in this handler.
                skill_table = _build_skill_action_table(metrics, sess_summary.get('hint_loaded', {}))
                # The "evolution" slice — read-only projection of the durable per-skill
                # Gate-B/churn ledger (no new counters written here, no schema change).
                # pruned_total is a top-level ledger field read off the manager (best-effort).
                evo_table = _build_skill_evolution_table(metrics)
                evo_slice = {
                    'aggregate': _build_skill_evolution_aggregate(
                        evo_table, sm.get_pruned_total()),
                    'table': evo_table,
                }
        except Exception:  # noqa: BLE001 — observability must never break the API
            skill_table = []
            evo_slice = _empty_skill_evolution_slice()
            ledger_source = {}
        return {
            'session': sess_summary,
            'configs': agent_pool.telemetry.get_config_comparison(),
            'agent_classes': agent_pool.telemetry.get_agent_class_summary(),
            'skills': agent_pool.telemetry.get_skill_usage_summary(),
            'skill_cache': agent_pool.telemetry.get_skill_cache_summary(),
            'recent_events': agent_pool.telemetry.get_recent_events(50),
            'hints': {'hint_stats': hint_stats, 'skill_table': skill_table,
                      'ledger_source': ledger_source},
            'evolution': evo_slice,
        }

    @app.get('/api/telemetry/export')
    async def api_telemetry_export():
        """Download the raw telemetry JSONL log file."""
        if agent_pool and hasattr(agent_pool, 'telemetry') and agent_pool.telemetry:
            path = agent_pool.telemetry.export_jsonl()
            if os.path.exists(path):
                return FileResponse(path, media_type='application/jsonlines', filename=os.path.basename(path))
        return JSONResponse(status_code=404, content={'message': 'No telemetry data available'})

    @app.get('/api/telemetry/dna_summary')
    async def get_dna_summary():
        """Return compact per-DNA-version telemetry aggregates (BUG_0528).

        Read-only aggregation over the existing ``prompt_hash``-labeled telemetry
        JSONL (the dna_cohort full scan) — no new telemetry events, no LLM calls.
        Cached ~30s via module-level ``_dna_summary_cache`` so the UI auto-refresh
        does not re-scan on every poll. The blocking scan runs off the event loop
        via ``asyncio.to_thread``. Any hiccup degrades to a well-shaped empty
        response so the panel never blanks or 500s.
        """
        now = time.time()
        if (_dna_summary_cache['data'] is not None
                and (now - _dna_summary_cache['ts']) < _DNA_SUMMARY_TTL):
            return _dna_summary_cache['data']
        try:
            from .prompts import dna
            from . import dna_cohort
            current_hash = dna.PROMPT_HASH
            current = {'dna_version': dna.DNA_VERSION, 'prompt_hash': current_hash}
            telemetry_dir, _ws = _dna_cohort_dirs()
            if telemetry_dir:
                records, _seen = await asyncio.to_thread(
                    dna_cohort.scan_telemetry_with_totals, telemetry_dir)
                versions = aggregate_dna_summary(records, current_hash)
            else:
                versions = []
            data = {'versions': versions, 'current': current}
        except Exception as e:  # noqa: BLE001 — observability must never break the API
            logger.debug('dna_summary aggregation failed: %s', e)
            data = {'versions': [], 'current': {}}
        _dna_summary_cache['data'] = data
        _dna_summary_cache['ts'] = time.time()
        return data

    # ── API Router Endpoints ──────────────────────────────────────────────
    @app.post('/api/dna_cohort')
    @app.get('/api/dna_cohort')
    async def api_dna_cohort(request: Request, data: dict = None):
        """On-demand DNA-cohort analysis. Runs the
        deterministic full-scan core over the live telemetry dir and returns the
        per-cohort results report. GET (or POST with an empty body) is strictly
        READ-ONLY (dry_run=True, no writes — the manual-pipeline path). A POST body
        with ``stage_cut: true`` AND ``candidate_content`` (the proposed new dna.py
        text) additionally stages a human-approve-only cut artifact for any
        CUT_CANDIDATE cohort. A fully-passing cohort only reaches CUT_CANDIDATE
        (and thus stages) when the body ALSO supplies ``candidate_diff_ready: true``
        and ``single_variable: true``; without them it stays READY and nothing is
        staged. Staging NEVER commits/edits dna.py; applying is a
        separate human action via ``POST /api/dna_cohort/approve``. The blocking
        scan runs off the event loop via asyncio.to_thread. No token by design: CORS
        is permissive; GET is read-only and POST only stages a human-approve-only
        cut, so the guardrail is the settings-gate + no-auto-commit, not a token."""
        from . import dna_cohort
        telemetry_dir, workspace_root = _dna_cohort_dirs()
        # GET is strictly read-only by the HTTP method itself (not just body-gated):
        # force dry_run/stage off so only a POST can stage a cut.
        is_get = request.method == 'GET'
        stage = (not is_get) and bool((data or {}).get('stage_cut'))
        candidate_content = (data or {}).get('candidate_content')
        # P3 cut flags: default False (READY-only). Supply both on a POST to make a
        # passing cohort reach CUT_CANDIDATE so stage_cut can then prepare the cut.
        candidate_diff_ready = bool((data or {}).get('candidate_diff_ready'))
        single_variable = bool((data or {}).get('single_variable'))
        dry_run = not stage
        try:
            report = await asyncio.to_thread(
                dna_cohort.run_and_report, telemetry_dir,
                workspace_root=workspace_root, dry_run=dry_run,
                stage_cut=stage, candidate_content=candidate_content,
                candidate_diff_ready=candidate_diff_ready,
                single_variable=single_variable,
            )
            return {'report': report, 'dry_run': dry_run, 'staged_cut': stage}
        except Exception as e:  # noqa: BLE001 — never let analysis break the API
            logger.error(f'dna_cohort run failed: {e}')
            return JSONResponse(status_code=500, content={'message': str(e)})

    @app.post('/api/dna_cohort/approve')
    async def api_dna_cohort_approve(data: dict):
        """HUMAN-ONLY apply of a staged DNA promotion cut. Rebuilds the staged
        artifact for ``candidate_hash`` and calls ``apply_approved_cut`` — stages to
        the git INDEX (``git apply --cached``), NO commit unless ``commit: true``. On
        a dirty tree (the common case) it does NOT force; it returns the exact manual
        command for the human. Never invoked by the periodic loop. No token by
        design: the guardrail is the settings-gate + human-only + no-auto-commit."""
        from . import dna_cohort
        candidate_hash = (data or {}).get('candidate_hash')
        commit = bool((data or {}).get('commit'))
        if not candidate_hash:
            return JSONResponse(status_code=400,
                                content={'message': 'candidate_hash required'})
        _telemetry_dir, workspace_root = _dna_cohort_dirs()
        repo_dir = dna_cohort.package_repo_root()
        # Single source of truth for the artifact layout + git commands (matches
        # exactly what prepare_cut wrote on disk).
        artifact = dna_cohort.CutArtifact.reconstruct(
            candidate_hash, repo_dir, workspace_root)
        if not os.path.exists(artifact.patch_path):
            return JSONResponse(status_code=404, content={
                'message': f'no staged cut for {candidate_hash!r} — POST /api/dna_cohort '
                           'with stage_cut+candidate_content first'})
        try:
            # Human-triggered apply only; run the git calls off the event loop.
            result = await asyncio.to_thread(
                dna_cohort.apply_approved_cut, artifact, commit=commit)
            return {'result': result, 'status': artifact.status, 'committed': commit}
        except Exception as e:  # noqa: BLE001
            logger.error(f'dna_cohort approve failed: {e}')
            return JSONResponse(status_code=500, content={'message': str(e)})


    def _endpoints_router_or_fail():
        """Return (api_router, None), or (None, JSONResponse 500) if no router is configured.

        Dedups the verbatim "No API router" guard repeated across the endpoint mutators.
        Closes over the create_app-locals agent_pool and JSONResponse (must stay nested).
        """
        if agent_pool is not None and hasattr(agent_pool, 'api_router'):
            return agent_pool.api_router, None
        return None, JSONResponse(status_code=500, content={'message': 'No API router'})

    async def _endpoint_op_result(ok: bool):
        """Shared ok→broadcast→{'status':'ok'} / else 404 tail for endpoint update & delete.

        Closes over the create_app-locals _broadcast_state and JSONResponse (must stay nested).
        """
        if ok:
            await _broadcast_state()
            return {'status': 'ok'}
        return JSONResponse(status_code=404, content={'message': 'Endpoint not found'})

    @app.get('/api/endpoints')
    async def api_list_endpoints():
        """List all configured API endpoints and agent priorities (raw config).

        The ADMIN_ONLY_READ gate blocks a VIEWER with 403; a controller reads raw
        provider keys because it can already write them, so no response masking
        (the WebUI uses the raw value; masking would corrupt a save round-trip).
        """
        if agent_pool and hasattr(agent_pool, 'api_router'):
            return agent_pool.api_router.to_dict()
        return {'endpoints': [], 'agent_priorities': {}}

    @app.post('/api/endpoints')
    async def api_add_endpoint(data: dict):
        """Add a new API endpoint."""
        router, err = _endpoints_router_or_fail()
        if err is not None:
            return err

        from agent_cascade.api_router import APIEndpoint
        try:
            ep = APIEndpoint(
                name=data.get('name', 'New Endpoint'),
                api_base=data.get('api_base', ''),
                api_key=data.get('api_key', 'EMPTY'),
                model=data.get('model', ''),
                model_type=data.get('model_type', 'auto'),
                enabled=data.get('enabled', True),
                max_retries=data.get('max_retries', 2),
                extra_body=data.get('extra_body') or {},
            )
            ep_id = router.add_endpoint(ep)
            await _broadcast_state()
            return {'status': 'ok', 'endpoint_id': ep_id}
        except Exception as e:
            return JSONResponse(status_code=400, content={'message': str(e)})

    @app.put('/api/endpoints/{endpoint_id}')
    async def api_update_endpoint(endpoint_id: str, data: dict):
        """Update an existing API endpoint."""
        router, err = _endpoints_router_or_fail()
        if err is not None:
            return err

        ok = router.update_endpoint(endpoint_id, data)
        return await _endpoint_op_result(ok)

    @app.delete('/api/endpoints/{endpoint_id}')
    async def api_delete_endpoint(endpoint_id: str):
        """Delete an API endpoint."""
        router, err = _endpoints_router_or_fail()
        if err is not None:
            return err

        ok = router.remove_endpoint(endpoint_id)
        return await _endpoint_op_result(ok)

    @app.post('/api/endpoints/priorities')
    async def api_set_priorities(data: dict):
        """Set agent-type API endpoint priorities.

        Body: { "agent_priorities": { "orchestrator": ["id1", "id2"], ... } }
        """
        router, err = _endpoints_router_or_fail()
        if err is not None:
            return err

        priorities = data.get('agent_priorities', {})
        for agent_type, endpoint_ids in priorities.items():
            router.set_agent_priorities(agent_type, endpoint_ids)
        agent_pool.refresh_session_endpoint_snapshot()  # BUG_0567 A.3: live-root manifest refresh
        await _broadcast_state()
        return {'status': 'ok'}

    @app.post('/api/endpoints/bulk')
    async def api_bulk_update_endpoints(data: dict):
        """Bulk update all endpoints and priorities (import-style; single edits use PUT).

        Body: { "endpoints": [...], "agent_priorities": {...}, "base_revision"? : N }.
        An optional ``base_revision`` (endpoints-list revision) is a stale-tab guard: a
        mismatch is logged but the bulk write still applies (last-write wins).
        """
        router, err = _endpoints_router_or_fail()
        if err is not None:
            return err

        from agent_cascade.settings_delta import log_stale_revision
        base_revision = data.get('base_revision')
        log_stale_revision(base_revision, _runtime_state.endpoints_revision, 'endpoints/bulk')
        router.from_dict(data)
        agent_pool.refresh_session_endpoint_snapshot()  # BUG_0567 A.3: live-root manifest refresh
        await _broadcast_state()
        return {'status': 'ok', 'endpoints_revision': _runtime_state.endpoints_revision}

    # ── MCP Config Endpoints (see build_mcp_router) ─────────────────────────
    app.include_router(build_mcp_router(agent_pool))

    # ── Image Gen Config Endpoints ─────────────────────────────────────────
    app.include_router(build_image_gen_router())

    # ── Media Gen Config Endpoints ─────────────────────────────────────────
    app.include_router(build_media_gen_router())

    # ── start_gen wrapper: spawns run_agent_thread in a daemon thread ─────
    def start_gen(history, runner, gen_id, loop, target=None):
        threading.Thread(target=run_agent_thread, args=(history, runner, gen_id, loop, target), daemon=True).start()

    # ── WebSocket ─────────────────────────────────────────────────────────

    @app.websocket('/ws/chat')
    async def ws_chat(websocket: WebSocket):
        # On loopback binds leave the WebUI control channel open (inert).
        # On non-loopback/mesh binds require a credential BEFORE accept() — same
        # predicate as REST (session_token query `token` or api_key query/header) —
        # else close with 1008 (policy violation).
        _ws_reason = _auth.ws_reject_reason(
            dict(websocket.headers), dict(websocket.query_params), api_sessions,
        )
        if _ws_reason is not None:
            # Best-effort audit of the rejected WS handshake (REST rejections are
            # audited; mirror it here). Guarded on auth_state so the disabled/inert
            # path never touches the audit logger or FS — preserving the invariant.
            if _auth.auth_state() != 'disabled':
                _ws_ip = _auth.best_client_ip(
                    dict(websocket.headers),
                    websocket.client[0] if websocket.client else None,
                )
                await _audit_event('WS', websocket.url.path, 401,
                                   _auth.KEY_NONE, 'none', _ws_ip)
            await websocket.close(code=1008, reason=_ws_reason)
            return
        await websocket.accept()

        # Assign a short id so command logs can attribute actions to a specific client.
        # Starlette's websocket.client is a (host, port) tuple, or None when unavailable.
        client_id = uuid.uuid4().hex[:8]
        websocket._ac_ws_client_id = client_id
        peer = f'{websocket.client[0]}:{websocket.client[1]}' if websocket.client else 'unknown'
        logger.info('[WS] client connected: id=%s from=%s', client_id, peer)

        ws_connections.add(websocket)

        # Send initial state
        try:
            init = {'type': 'state', **build_state()}
            await websocket.send_text(json.dumps(init, ensure_ascii=False, default=str))
        except Exception as e:
            logger.error(f"WebSocket initial state send failed: {e}", exc_info=True)
            ws_connections.discard(websocket)
            # Close with error code so client knows something went wrong
            try:
                await websocket.close(code=1011, reason='Server error building initial state')
            except Exception:
                pass
            return

        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError as e:
                    logger.warning(f"Malformed WebSocket message received (skipping): {e}")
                    continue

                # ── Dispatch to WsMessageHandler ─────────────────────────────────
                handler = WsMessageHandler(
                    session=session, agent_pool=agent_pool, agents=agents, send_queue=_get_send_queue(),
                    broadcast_fn=broadcast, build_state_fn=build_state, start_gen_fn=start_gen,
                    session_lock=session_lock, app=app,
                    client_id=websocket._ac_ws_client_id,
                )
                await handler.dispatch(data)

        except WebSocketDisconnect:
            pass
        except Exception as e:
            logger.error(f"WebSocket handler error for client: {e}")
            traceback.print_exc()
        finally:
            ws_connections.discard(websocket)
            logger.info('[WS] client disconnected: id=%s', client_id)

    # ── Serve frontend static files (see build_static_router) ──────────────
    app.include_router(build_static_router())

    app.include_router(build_parse_media_router())

    # Start media cleanup scheduler (non-critical)
    from agent_cascade.utils.media_utils import start_media_cleanup_scheduler
    try:
        start_media_cleanup_scheduler(max_age_days=30, interval_hours=6)
    except Exception as e:
        logger.warning(f"Media cleanup scheduler failed to start (non-critical): {e}")

    # Start log retention scheduler (non-critical; disabled when LOG_RETENTION_DAYS <= 0)
    from agent_cascade.settings import LOG_RETENTION_ARCHIVE, LOG_RETENTION_DAYS, LOG_RETENTION_INTERVAL_HOURS
    from agent_cascade.utils.log_retention import start_log_retention_scheduler
    if LOG_RETENTION_DAYS > 0:
        try:
            start_log_retention_scheduler(retention_days=LOG_RETENTION_DAYS,
                                          interval_hours=LOG_RETENTION_INTERVAL_HOURS,
                                          archive=LOG_RETENTION_ARCHIVE)
        except Exception as e:
            logger.warning(f"Log retention scheduler failed to start (non-critical): {e}")

    # Start the 7z log archive sweep (non-critical; one-shot daemon thread, runs in parallel with boot)
    from agent_cascade.settings import LOGS_ARCHIVE_ON_STARTUP
    from agent_cascade.utils.log_retention import start_logs_archive_7z_thread
    if LOGS_ARCHIVE_ON_STARTUP:
        try:
            start_logs_archive_7z_thread()
        except Exception as e:
            logger.warning(f"logs_archive_7z startup thread failed to start (non-critical): {e}")

    return app


if __name__ == '__main__':
    from agent_cascade.log import init_logging, logger
    init_logging()

    import uvicorn

    from agent_cascade.agent_pool import AgentPool

    # Resolve project root: api_server.py lives inside agent_cascade/, so go up one level
    PROJECT_ROOT = Path(__file__).resolve().parent.parent

    parser = argparse.ArgumentParser(description='AgentCascade API Server')
    parser.add_argument('--host', type=str, default=os.getenv('AGENT_CASCADE_HOST', '127.0.0.1'),
                        help='Host to bind to (BUG_0435: loopback default)')
    parser.add_argument('--port', type=int, default=12345, help='Port to bind to')
    parser.add_argument('--workspace', type=str, default=str(DEFAULT_WORKSPACE), help='Workspace directory')
    parser.add_argument('--idle-timeout', type=float, default=None,
                        help='Seconds of inactivity before auto-dismissing an idle agent (default: 1600). '
                             'Also settable via AGENT_CASCADE_IDLE_TIMEOUT env var.')
    parser.add_argument('--system-agent-idle-timeout', type=float, default=None,
                        help='Idle timeout for system agents (Compressor/Security) (default: 300). 0=off. '
                             'Also settable via AGENT_CASCADE_SYSTEM_AGENT_IDLE_TIMEOUT env var.')
    parser.add_argument('--idle-check-interval', type=float, default=None,
                        help='Seconds between idle-check sweeps (default: 60). '
                             'Also settable via AGENT_CASCADE_IDLE_CHECK_INTERVAL env var.')
    parser.add_argument('--fresh', action='store_true',
                        help='Start with a fresh session — do not load conversation history from log files.')
    parser.add_argument('--yolo', action='store_true', default=False,
                        help='DANGEROUS: when Auto-Ask Security is OFF, auto-approve every '
                             'user-bound approval (no Telegram push, no blocking wait, AFK '
                             'auto-reject overridden). No-op while Auto-Ask Security is ON.')
    args = parser.parse_args()

    # --yolo launch warning (BUG_0488): printed exactly once at startup.
    if args.yolo:
        logger.warning('!! --yolo: DANGEROUS - all security approvals are auto-approved; '
                       'running fully autonomous')

    # Initialize the global agent_pool
    initial_llm_cfg = {
        'model': os.getenv('AGENT_CASCADE_MODEL', DEFAULT_LLM_MODEL),
        'api_base': os.getenv('AGENT_CASCADE_API_BASE', DEFAULT_LLM_API_BASE),
        'api_key': os.getenv('AGENT_CASCADE_API_KEY', DEFAULT_LLM_API_KEY),
        # LLM generation params (persisted to config/api_endpoints.json::default_llm_cfg).
        'max_output_tokens': DEFAULT_MAX_OUTPUT_TOKENS,
        'stop_sequences': DEFAULT_STOP_SEQUENCES,  # LLM stop-sequences param (NOT the UI Stop button).
        'timeout': DEFAULT_LLM_TIMEOUT,
        # Tool output char limits (defaults from user config).
        # tool_result_max_chars must match DEFAULT_TOOL_RESULT_MAX_CHARS (global net: 25k trigger).
        'tool_result_max_chars': DEFAULT_TOOL_RESULT_MAX_CHARS,
        'wild_read_truncation_chars': DEFAULT_WILD_READ_TRUNCATION_CHARS,
        'grep_char_limit': DEFAULT_GREP_CHAR_LIMIT,
        'grep_spillover': DEFAULT_GREP_SPILLOVER,
        'shell_char_limit': DEFAULT_SHELL_CHAR_LIMIT,
        'code_char_limit': DEFAULT_CODE_CHAR_LIMIT,
        'list_dir_char_limit': DEFAULT_LIST_DIR_CHAR_LIMIT,
        'read_file_max_chars': DEFAULT_READ_FILE_MAX_CHARS,
        # Memory-hint feature — OFF by default.
        # memory_hint_threshold is an optional override floor for the adaptive gate;
        # 0 = pure adaptive behavior (the primary gate is self-calibrating).
        'memory_hint_enabled': DEFAULT_MEMORY_HINT_ENABLED,
        'memory_hint_threshold': DEFAULT_MEMORY_HINT_THRESHOLD,
        'memory_hint_max_entries': DEFAULT_MEMORY_HINT_MAX_ENTRIES,
        'memory_hint_query_chars': DEFAULT_MEMORY_HINT_QUERY_CHARS,
        'memory_hint_skill_query_chars': DEFAULT_MEMORY_HINT_SKILL_QUERY_CHARS,
        'memory_hint_cooldown_seconds': DEFAULT_MEMORY_HINT_COOLDOWN_SECONDS,
        # Skill suggestions within memory hints (sub-toggle under memory_hint_enabled).
        'memory_hint_skill_suggestions': DEFAULT_MEMORY_HINT_SKILL_SUGGESTIONS,
        # Raise-only override floor for the skill sub-pipeline. 0 = pure adaptive.
        'memory_hint_skill_threshold': DEFAULT_MEMORY_HINT_SKILL_THRESHOLD,
        # Auto-load a repeatedly-hinted skill: master toggle, plus the
        # per-session hint count at which a not-yet-loaded hinted skill auto-loads.
        'memory_hint_skill_autoload_enabled': DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_ENABLED,
        'memory_hint_skill_autoload_threshold': DEFAULT_MEMORY_HINT_SKILL_AUTOLOAD_THRESHOLD,
        # BUG_0469: OFF-by-default relevance/recency auto-load gate + [0,1] relevance band.
        'memory_hint_skill_relevance_gate': DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_GATE,
        'memory_hint_skill_relevance_band': DEFAULT_MEMORY_HINT_SKILL_RELEVANCE_BAND,
        # Skill invalidation (adaptive count-cap) — the startup rebalance pass runs by default.
        'skill_auto_invalidate_enabled': DEFAULT_SKILL_AUTO_INVALIDATE_ENABLED,
        'skill_active_target_k': SKILL_ACTIVE_TARGET_K,
        'skill_active_min_cap': SKILL_ACTIVE_MIN_CAP,
        'skill_active_max_cap': SKILL_ACTIVE_MAX_CAP,
        # Task-aware skill cache — ON by default (full mode: active machinery + commit).
        'skill_cache_active_enabled': SKILL_CACHE_ACTIVE_ENABLED,
        'skill_cache_commit_enabled': SKILL_CACHE_COMMIT_ENABLED,
        # Skill-scoring constants read from llm_cfg, with identical defaults in pool/core.py and
        # manager.py; the config handlers and frontend inputs read the same keys — seeding here
        # keeps the keys visible to any consumer. Defaults come from the single source-of-truth table.
        **{key: spec['default'] for key, spec in SKILL_SCORE_SETTINGS.items()},
        # Always-protected (unremovable) meta-skill set — STRING setting; seeded via
        # format_skill_always_protected() so the canonical sorted order is enforced everywhere.
        'skill_always_protected': format_skill_always_protected(SKILL_ALWAYS_PROTECTED_DEFAULT),
        # Candidate-promotion gate keys read from llm_cfg; numeric defaults from the shared
        # clamp table (env-derived), candidate_expiry_policy seeded from the env-derived constant.
        **{key: spec['default'] for key, spec in CANDIDATE_GATE_SETTINGS.items()},
        'candidate_expiry_policy': normalize_candidate_expiry_policy(CANDIDATE_EXPIRY_POLICY),
    }

    # Resolve idle timeout settings: CLI > env var > default (matches settings.py AGENT_IDLE_TIMEOUT)
    idle_timeout = args.idle_timeout if args.idle_timeout is not None else float(os.getenv('AGENT_CASCADE_IDLE_TIMEOUT', AGENT_IDLE_TIMEOUT))
    system_idle_timeout = args.system_agent_idle_timeout if args.system_agent_idle_timeout is not None else float(os.getenv('AGENT_CASCADE_SYSTEM_AGENT_IDLE_TIMEOUT', SYSTEM_AGENT_IDLE_TIMEOUT))
    idle_check_interval = args.idle_check_interval if args.idle_check_interval is not None else float(os.getenv('AGENT_CASCADE_IDLE_CHECK_INTERVAL', AGENT_IDLE_CHECK_INTERVAL))

    # Create OperationManager for blocking user approvals on mutating operations
    from agent_cascade.operation_manager import OperationManager
    try:
        operation_mgr = OperationManager(base_dir=args.workspace)
        logger.debug('OperationManager initialized with base_dir: %s', args.workspace)
    except Exception as e:
        logger.error('[FATAL] OperationManager initialization failed: %s', e)
        raise SystemExit(1)

    try:
        from agent_cascade.settings import resolve_agents_dir
        agent_pool = AgentPool(
            llm_cfg=initial_llm_cfg,
            agents_dir=str(resolve_agents_dir(fallback=PROJECT_ROOT)),  # C1: AGENT_CASCADE_AGENTS_DIR
            workspace_dir=args.workspace,
            operation_manager=operation_mgr,
        )
        logger.debug('AgentPool created successfully')
    except Exception as e:
        logger.error('[FATAL] AgentPool creation failed: %s', e)
        raise SystemExit(1)

    operation_mgr.agent_pool = agent_pool

    # Thread --yolo into live runtime state (read by request_user_approval).
    agent_pool.yolo_mode = bool(args.yolo)

    # Live-apply the persisted skill-hint bandit weight into memory_hint.manager's
    # module namespace (same import-time-copy concern as compression_review_max_retries above).
    from agent_cascade.config_handlers import apply_skill_bandit_weight
    apply_skill_bandit_weight(getattr(agent_pool.settings, 'skill_bandit_weight', PoolSettings.skill_bandit_weight))

    # Apply CLI/env overrides via config handlers (before any WebSocket connections exist).
    # Uses handlers directly for validation and consistency with runtime updates.
    from agent_cascade.config_handlers import CONFIG_HANDLERS

    # Only apply + persist a key when it was EXPLICITLY overridden (CLI arg not None, or the
    # env var is present). When nothing was overridden we must NOT touch pool.settings nor
    # re-save: the values loaded from pool_settings.json in AgentPool.__init__ are the user's
    # persisted preferences and would otherwise be clobbered by the hardcoded defaults on every boot.
    startup_cfg = {}
    if args.idle_timeout is not None or os.getenv('AGENT_CASCADE_IDLE_TIMEOUT') is not None:
        startup_cfg['idle_timeout_seconds'] = idle_timeout
    if (args.system_agent_idle_timeout is not None
            or os.getenv('AGENT_CASCADE_SYSTEM_AGENT_IDLE_TIMEOUT') is not None):
        startup_cfg['system_agent_idle_timeout_seconds'] = system_idle_timeout
    if (args.idle_check_interval is not None
            or os.getenv('AGENT_CASCADE_IDLE_CHECK_INTERVAL') is not None):
        startup_cfg['idle_check_interval'] = idle_check_interval

    if startup_cfg:
        for key in startup_cfg:
            handler = CONFIG_HANDLERS.get(key)
            if handler:
                try:
                    handler(startup_cfg, agent_pool, [])
                except Exception as e:
                    logger.warning(f"[INIT] Config update failed for '{key}': {e}")

        if hasattr(agent_pool, '_save_pool_settings'):
            agent_pool._save_pool_settings()  # Persist the explicitly-overridden values

    # Create the root orchestrator instance in the new pool (use lowercase to match template key)
    try:
        root_instance = agent_pool.create_instance('Maine', 'orchestrator')
        logger.debug("Orchestrator instance '%s' created", root_instance.instance_name)
    except Exception as e:
        logger.error('[FATAL] Failed to create orchestrator instance: %s', e)
        raise SystemExit(1)

    # Initialize MCP servers from config/mcp_servers.json at startup (dedicated local file,
    # not sourced from browser/pool_settings). Deferred here because templates' function_map
    # must exist before tool registration. Deduplicated to shared_init so the
    # active boot path and this monolithic path share one implementation.
    from agent_cascade.shared_init import initialize_mcp_servers as _init_mcp_servers
    _init_mcp_servers(agent_pool, PROJECT_ROOT)

    # Start background services (idle checker thread, etc.)
    try:
        agent_pool.start()
        logger.debug('AgentPool background services started')
    except Exception as e:
        logger.error('[FATAL] Failed to start AgentPool background services: %s', e)
        raise SystemExit(1)

    # Get the orchestrator agent template for create_app (new pool separates instances from templates)
    orch_agent = agent_pool.get_agent('orchestrator')

    # Inject system message into Maine's conversation so the soul content flows into the instance
    sys_msg_content = _extract_system_message(orch_agent)

    if sys_msg_content:
        from agent_cascade.llm.schema import SYSTEM, Message
        maine_inst = agent_pool.get_instance(root_instance.instance_name)
        if maine_inst and not maine_inst.conversation:
            # PR3 migration: Use centralized API for system message append at server startup
            maine_inst.append_messages([Message(role=SYSTEM, content=sys_msg_content)])

    # Build full agents list from pool templates (matching _build_agents_list order)
    # This ensures the dropdown index correctly maps to the actual agent template
    all_agents = [agent_pool.get_agent(name) for name in agent_pool.list_agents()]
    # Filter out None entries in case get_agent fails for some template
    all_agents = [a for a in all_agents if a is not None]
    # Ensure orchestrator is at index 0 so it's always the default fallback
    if 'orchestrator' in agent_pool.agents:
        orch = agent_pool.agents['orchestrator']
        all_agents = [orch] + [a for a in all_agents if a != orch]

    try:
        app = create_app(agents=all_agents, agent_pool=agent_pool, config={'fresh_session': args.fresh})
        logger.debug('FastAPI app created successfully')
    except Exception as e:
        logger.error('[FATAL] Failed to create API server app: %s', e)
        raise SystemExit(1)

    port = args.port

    # Bind on the SAME host the gate enforces on (single source of truth).
    # The gate's effective_host() reads AGENT_CASCADE_HOST live, so seeding that env
    # var from the CLI --host makes the bind interface and enforcement agree. Without
    # this, `--host 0.0.0.0` with no env would bind non-loopback (REST enforced) while
    # the WS gate read loopback and accepted ANY remote client on shell-capable
    # /ws/chat. Default --host already tracks the env, so this only matters for an
    # explicit --host override.
    from agent_cascade import auth as _auth
    os.environ['AGENT_CASCADE_HOST'] = args.host
    _bind_host = _auth.effective_host()

    # Fail-closed boot rule — a non-loopback bind with no server key must refuse to
    # start. OUTSIDE the uvicorn try so the RuntimeError aborts rather than being
    # caught as a generic crash; runs BEFORE the ready-banner so a refused boot never
    # prints "ready!".
    try:
        _auth.check_boot_preconditions(_bind_host)
    except RuntimeError as e:
        logger.error('[FATAL] %s', e)
        raise SystemExit(1)

    # Ready banner — reported only after the boot guard passed.
    disp_host = '127.0.0.1' if _bind_host in ('0.0.0.0', '0.0.0.0:') else _bind_host
    logger.info('\n[OK] API Server ready!')
    logger.info('    -> Open http://%s:%d in your browser', disp_host, port)
    logger.info('    -> WebSocket at ws://%s:%d/ws/chat', disp_host, port)
    logger.info('    -> REST API at http://%s:%d/api/', disp_host, port)
    logger.info('=' * 50)

    # Set up graceful shutdown handler
    def handle_shutdown(signum, frame):
        logger.info('\n[INFO] Initiating graceful shutdown...')
        agent_pool.stopped = True
        if settings.ENABLE_STACK_SWAP and settings.SNAPSHOT_AUTOSAVE_ENABLED and agent_pool:
            if not getattr(agent_pool, '_stack_saved_on_exit', False):
                agent_pool._stack_saved_on_exit = True
                try:
                    from agent_cascade import snapshot
                    snapshot.snapshot_stack(agent_pool, trigger='shutdown')
                except Exception as e:
                    logger.warning('[STACK_SWAP] shutdown autosave failed (non-fatal): %s', e)
        # Stop the Telegram bridge in-process daemon thread (PTB stop + join) before exiting.
        tg_supervisor = getattr(agent_pool, 'telegram_supervisor', None)
        if tg_supervisor is not None:
            try:
                tg_supervisor.stop()
            except Exception as e:
                logger.debug(f"Telegram bridge stop during shutdown failed (non-critical): {e}")
        if hasattr(agent_pool, 'operation_manager') and agent_pool.operation_manager:
            try:
                agent_pool.operation_manager.cleanup_backups()
            except Exception as e:
                logger.debug(f"Backup cleanup failed during shutdown (non-critical): {e}")
        logger.info('[INFO] Terminated.')
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_shutdown)
    if os.name != 'nt':
        signal.signal(signal.SIGTERM, handle_shutdown)

    # (Fail-closed boot guard already ran above, before the ready banner,
    # and seeded AGENT_CASCADE_HOST so the gate and the bind share one host.)

    try:
        # Inlined base64 media (image/audio/video) rides inside a single WS text frame,
        # so uvicorn/websockets enforces the inbound frame ceiling BEFORE the message
        # handler runs: an oversized frame closes the whole session (1009) and loses
        # in-flight work. Set it explicitly rather than rely on the version-dependent
        # default. The client caps each non-image attachment at 6 MiB raw (app.js
        # MAX_INLINE_MEDIA_BYTES); base64 inflates ~4/3 -> ~8 MiB inline, leaving ~2x
        # headroom against this 16 MiB frame limit. Keep the two values consistent.
        uvicorn.run(app, host=_bind_host, port=port, ws_max_size=16 * 1024 * 1024)
    except OSError as e:
        if e.errno == 98 or 'address already in use' in str(e).lower():
            logger.error('[FATAL] Port %d is already in use. Use --port to specify a different port.', port)
        else:
            logger.error('[FATAL] Server failed to start: %s', e)
        raise SystemExit(1)
    except Exception as e:
        logger.error('[FATAL] Server crashed: %s', e)
        raise SystemExit(1)
