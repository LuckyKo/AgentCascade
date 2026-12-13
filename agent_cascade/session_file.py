"""
Session-file manifest (BUG_0473) — a session's single source of truth.

A *session file* (``<instance-log-dir>/sessions/<stem>.session.json``) holds a session's
identity (``session_id`` + ``agent_class`` / ``instance_name`` / ``display_name`` / ``caption``),
its log pointers (``active_log_path`` + ``chapter_log_paths`` + ``l2_spine``) and the runtime
metadata that used to live only in the JSONL's line-1 ``metadata`` block. With this file present
it is authoritative; the line-1 metadata becomes a legacy mirror read only when no session file
exists. It deliberately does NOT carry integrity/cryptographic data — ``stack_state`` is an
embedded copy of the newest :class:`agent_cascade.snapshot.SnapshotEnvelope` (its ``log``
references stay the integrity source of truth in :mod:`agent_cascade.snapshot`).

This module is schema-versioned and additive. It lives next to the instance logs (a ``sessions/``
subdir) so the non-recursive top-level ``*.jsonl`` scans — boot-scan, FTS index, retention — never
see it, and the retention ``*.jsonl`` globs never match ``.session.json`` (a manifest cannot be
aged away). All reads/writes route through the instance-aware resolver in :mod:`agent_cascade.instance_id`,
so per-instance isolation is inherited, never hardcoded.
"""

from __future__ import annotations

import json
import os
import threading
from functools import partial
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

# The per-instance log dir already carries the instance suffix (it is the output of
# ``make_instance_dir``), so hanging the manifest dir off it inherits isolation for free.
# This is the single definition of the subdir name — the resolver in instance_id.py and the
# minting site in agent_instance_logger.py both funnel through here, so they can never drift.
SESSION_FILES_SUBDIR = 'sessions'

# On-disk schema version. Bump only on a breaking field change; readers must stay tolerant of
# older versions (``from_dict`` ignores unknown keys and defaults missing ones).
SCHEMA_VERSION = 2


# ── from_dict field registry (single source of truth for the on-disk field set) ──
# Fail-soft coercers: each takes (raw, key) and degrades a malformed/missing value to the
# field's default so one bad value never blanks a whole listing.
def _coerce_str(raw: Dict[str, Any], key: str, default: str = '') -> str:
    v = raw.get(key, default)
    return v if isinstance(v, str) else default


def _coerce_optional_str(raw: Dict[str, Any], key: str) -> Optional[str]:
    """Return the value when it is a non-empty str, else None.

    Used for ``bespoke_base_override``: a missing, empty or malformed value degrades to
    None (= 'derive the base from the template'), never to a spurious empty-string base.
    """
    v = raw.get(key)
    return v if isinstance(v, str) and v else None


def _coerce_list(raw: Dict[str, Any], key: str) -> List[Any]:
    v = raw.get(key)
    return list(v) if isinstance(v, list) else []


def _coerce_dict(raw: Dict[str, Any], key: str) -> Dict[str, Any]:
    v = raw.get(key)
    return dict(v) if isinstance(v, dict) else {}


def _coerce_schema_version(raw: Dict[str, Any], key: str) -> int:
    v = raw.get(key)
    return v if isinstance(v, int) else SCHEMA_VERSION


# One (field_name, coercer) entry per ``SessionFile`` dataclass field, in declaration order.
# KEEP IN LOCK-STEP with the dataclass fields: a newly-added field needs a matching entry here
# or it is silently dropped on load (the exact drift this registry exists to prevent).
_SESSION_FILE_FIELDS: Tuple[Tuple[str, Any], ...] = (
    ('session_id', _coerce_str),
    ('agent_class', _coerce_str),
    ('instance_name', _coerce_str),
    ('schema_version', _coerce_schema_version),
    ('display_name', _coerce_str),
    ('caption', _coerce_str),
    ('created_at', _coerce_str),
    ('last_update', _coerce_str),
    ('active_log_path', _coerce_str),
    ('chapter_log_paths', _coerce_list),
    ('parent_instance', _coerce_str),
    ('stack_state', _coerce_dict),
    ('working_dir', _coerce_str),
    ('supervisor', partial(_coerce_str, default='System')),
    ('extra_work_folders_ro', _coerce_list),
    ('extra_work_folders_rw', _coerce_list),
    ('agent_priorities_snapshot', _coerce_dict),
    ('bespoke_base_override', _coerce_optional_str),
    ('l2_spine', _coerce_list),
)


def session_files_dir_for_log_dir(log_dir) -> Path:
    """Return the session-files dir for an already-resolved (instance-scoped) log dir.

    Kept separate from :func:`agent_cascade.instance_id.get_session_files_dir` (which takes a
    pool) so callers that only have a log directory — e.g. the logger minting a manifest next to
    the log it just created — share the exact same derivation without importing a pool.
    """
    return Path(log_dir) / SESSION_FILES_SUBDIR


@dataclass
class SessionFile:
    """A versioned session manifest: identity + pointers + runtime metadata.

    ``stack_state`` is the embedded newest :class:`agent_cascade.snapshot.SnapshotEnvelope`
    dict (BUG_0478) — its ``log`` references (path + message_count + offset + prefix_sha256)
    carry the integrity data; this module never self-validates or self-hashes them.
    """

    session_id: str
    agent_class: str
    instance_name: str
    schema_version: int = SCHEMA_VERSION
    display_name: str = ''
    caption: str = ''
    created_at: str = ''
    last_update: str = ''
    active_log_path: str = ''
    chapter_log_paths: List[str] = field(default_factory=list)
    # ROOT-ONLY marker (BUG_0478 Phase 1): '' means this manifest belongs to the root
    # instance; a non-empty value names the parent and marks the manifest a subagent's.
    parent_instance: str = ''
    # Embedded stack snapshot (BUG_0478): the newest frozen fleet envelope for this stack,
    # populated by the stack-swap write path (park/activate/snapshot) — never from line-1
    # metadata; a freshly minted manifest leaves it at the default {}.
    stack_state: Dict[str, Any] = field(default_factory=dict)
    working_dir: str = ''
    supervisor: str = 'System'
    extra_work_folders_ro: List[str] = field(default_factory=list)
    extra_work_folders_rw: List[str] = field(default_factory=list)
    agent_priorities_snapshot: Dict[str, Any] = field(default_factory=dict)
    # BUG_0568: a caller-authored base for a bespoke root/job, stashed on the live instance
    # as _bespoke_base_override and persisted here so a save→restore cycle keeps it (the
    # single builder then composes conv[0] from it instead of re-deriving from the template).
    # None = derive from template (the normal case). Mirrors the agent_priorities_snapshot
    # save/restore flow (written to line-1 metadata, read back via from_metadata).
    bespoke_base_override: Optional[str] = None
    l2_spine: List[Any] = field(default_factory=list)

    @classmethod
    def from_metadata(cls, *, session_id: str, metadata: Optional[Dict[str, Any]],
                      active_log_path: str) -> 'SessionFile':
        """Build a manifest by mapping the JSONL line-1 ``metadata`` block onto the schema.

        The mapping is the single authority for "manifest matches line-1 metadata
        field-for-field" (tested explicitly). ``session_id`` comes from the immutable log
        filename stem; ``active_log_path`` from the logger's current path (mirrors
        ``metadata['current_log_path']``); ``created_at`` from ``start_timestamp``.
        """
        meta = metadata or {}
        return cls(
            session_id=session_id,
            agent_class=meta.get('agent_class', ''),
            instance_name=meta.get('instance_name', ''),
            display_name=meta.get('display_name', ''),
            caption=meta.get('caption', ''),
            created_at=meta.get('start_timestamp', ''),
            last_update=meta.get('last_update', ''),
            active_log_path=active_log_path or meta.get('current_log_path', ''),
            parent_instance=meta.get('parent_instance', '') or '',
            working_dir=meta.get('working_dir', ''),
            supervisor=meta.get('supervisor', 'System'),
            extra_work_folders_ro=list(meta.get('extra_work_folders_ro', [])),
            extra_work_folders_rw=list(meta.get('extra_work_folders_rw', [])),
            agent_priorities_snapshot=dict(meta.get('agent_priorities_snapshot', {})),
            bespoke_base_override=(meta.get('bespoke_base_override') or None),
            l2_spine=list(meta.get('l2_spine', [])),
        )

    def to_dict(self) -> Dict[str, Any]:
        """Serializable dict (includes ``schema_version``)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> 'SessionFile':
        """Reconstruct tolerantly from an on-disk dict — unknown keys ignored, missing ones default.

        Fail-soft on type mismatches: a malformed list/dict field degrades to the default rather
        than raising, so one bad value never blanks a whole listing. The field set is the single
        module-level ``_SESSION_FILE_FIELDS`` registry (one entry per dataclass field); add the
        matching registry entry when you add a field, or it is silently dropped on load.
        """
        return cls(**{name: coercer(raw, name) for name, coercer in _SESSION_FILE_FIELDS})


def session_file_path(sessions_dir, session_id: str) -> Path:
    """Canonical on-disk path for a session file under ``sessions_dir``."""
    return Path(sessions_dir) / f'{session_id}.session.json'


def write_session_file(session_file: SessionFile, sessions_dir) -> Path:
    """Atomically write ``session_file`` as ``<sessions_dir>/<session_id>.session.json``.

    Atomic write contract: write to a ``.tmp`` sibling, fsync, then ``os.replace`` so a
    crash mid-write leaves the previous file (or nothing) intact, never a truncated
    manifest. Returns the final path.
    """
    sessions_dir = Path(sessions_dir)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    final_path = session_file_path(sessions_dir, session_file.session_id)
    tmp_path = final_path.with_suffix('.tmp')
    payload = session_file.to_dict()
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, final_path)
    return final_path


# ── BUG_0483 A7 (§9.5): session-manifest RMW serialization ───────────────────
# ``write_session_file`` is atomic per write (tmp + fsync + os.replace), but the
# manifest writers do read-modify-write (resolve -> mutate -> write): a field one
# writer sets (e.g. the park's ``stack_state``) can be silently dropped by a
# concurrent writer that loaded the manifest before the first write landed (lost
# update). One RLock per sessions-dir serializes the whole RMW; the mint writers
# route through it too so their check-then-mint cannot interleave either.
#
# Lock order: the manifest lock is a LEAF — held only around plain file I/O, never
# while holding a pool/instance/compression lock, and it never acquires one. The
# chapter-rotation path therefore takes it AFTER the conversation step
# (compression/core.py Phase-3 ``_compression_lock``), never before, and no
# inversion is possible from any other site.

_SESSION_DIR_LOCKS: Dict[str, threading.RLock] = {}
_SESSION_DIR_LOCKS_GUARD = threading.Lock()


def _session_dir_lock(sessions_dir):
    """The shared per-sessions-dir :class:`threading.RLock`, created lazily."""
    key = os.path.normcase(os.path.abspath(str(sessions_dir)))
    with _SESSION_DIR_LOCKS_GUARD:
        lock = _SESSION_DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SESSION_DIR_LOCKS[key] = lock
        return lock


def locked_session_rmw(sessions_dir, mutator):
    """Run the zero-arg ``mutator()`` under the sessions-dir lock (BUG_0483 A7).

    ``mutator`` performs the whole read-modify-write — resolve/load the manifest,
    mutate it, :func:`write_session_file` — so concurrent writers on the same dir
    can never interleave a stale read with a write. Returns whatever ``mutator``
    returns; the lock is re-entrant, so a nested RMW on the same dir is safe.
    """
    with _session_dir_lock(sessions_dir):
        return mutator()


def load_session_file(path) -> Optional[SessionFile]:
    """Load a session file, returning ``None`` on any read/parse failure (fail-soft).

    A missing/corrupt manifest is treated as "no session file here" so callers fall back to the
    legacy ``*.jsonl`` path, never crash a scan.
    """
    try:
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return SessionFile.from_dict(raw)


def iter_root_session_files(sessions_dir) -> Iterator[Tuple[Path, SessionFile]]:
    """Yield ``(path, SessionFile)`` for every ROOT manifest under ``sessions_dir``.

    Single definition of the root-only scan (BUG_0478 Phase 1): subagent manifests
    (non-empty ``parent_instance``) are skipped, unreadable/corrupt files are skipped
    fail-soft (same contract as :func:`load_session_file`), and entries come back in
    sorted filename order. A missing/unreadable directory yields nothing.
    """
    try:
        entries = sorted(Path(sessions_dir).glob('*.session.json'))
    except OSError:
        return
    for path in entries:
        sf = load_session_file(path)
        if sf is None or sf.parent_instance:
            continue
        yield path, sf


def resolve_log_pointer(pointer, log_dir) -> str:
    """Resolve one log pointer (absolute or relative to ``log_dir``) to a path string.

    The base-resolution primitive shared by :func:`resolve_active_log_path` (BUG_0473 P3) and
    the FTS chapter-pointer enumeration (BUG_0473 P4), so an ``active_log_path`` and a
    ``chapter_log_paths`` entry can never disagree on spelling:

    - absolute pointer  -> used as-is;
    - relative pointer  -> resolved against ``log_dir`` (the instance log dir the manifest's
      ``sessions/`` subdir hangs off);
    - empty pointer     -> ``''``.

    Returns a path string; existence is the caller's decision.
    """
    raw = pointer or ''
    if not raw:
        return ''
    path = Path(raw)
    if path.is_absolute():
        return str(path)
    if log_dir is not None:
        return str(Path(log_dir) / raw)
    return str(path)


def resolve_active_log_path(sf: SessionFile, log_dir) -> str:
    """Resolve a manifest's ``active_log_path`` to a concrete ``*.jsonl`` path (BUG_0473 P3).

    The single source of truth for "where is the session's active log", so the P0 mint, the P2
    listing (``api_server``) and the loader (``session_io``) can never drift on base semantics.
    The absolute/relative resolution is shared with the FTS chapter pointers via
    :func:`resolve_log_pointer`; this adds the one active-log-specific rule — an empty pointer
    falls back to the P0 co-location ``log_dir/<session_id>.jsonl``.

    Returns a path string; existence is the caller's decision (the listing needs it, the loader
    does not). Returns ``''`` only when there is no pointer and no resolvable base.
    """
    resolved = resolve_log_pointer(sf.active_log_path, log_dir)
    if resolved:
        return resolved
    if log_dir is not None and sf.session_id:
        return str(Path(log_dir) / f'{sf.session_id}.jsonl')   # P0 co-located the log beside its manifest
    return ''


def _log_ref_matches(active_log_path, target_name_normcase: str) -> bool:
    """True when ``active_log_path`` (manifest pointer) names the same file as ``target_name``.

    Compares basenames so absolute-vs-relative pointer spelling does not matter — the same
    spelling-invariance the legacy basename join relied on.
    """
    if not active_log_path:
        return False
    return os.path.normcase(Path(active_log_path).name) == target_name_normcase


def _manifest_references_log(sf: Optional[SessionFile], target_name_normcase: str) -> bool:
    """True when ``sf`` (if any) is a manifest whose ``active_log_path`` names ``target_name_normcase``.

    ``target_name_normcase`` is the log's basename, already ``os.path.normcase``-folded — the
    caller supplies it pre-normcased, as :func:`_log_ref_matches` expects. The single "does this
    manifest point at this log" predicate, shared by the fast path and the post-rotation scan in
    :func:`resolve_session_file` so the two can never drift.
    """
    return sf is not None and bool(sf.session_id) and _log_ref_matches(
        sf.active_log_path, target_name_normcase)


def resolve_session_file(log_path) -> Optional[SessionFile]:
    """Resolve the session-file manifest for ``log_path`` (its immutable ``session_id`` manifest).

    BUG_0473 P3: the single rotation-aware manifest resolver. Returns the ``SessionFile`` or
    ``None``, so callers get one disk read from one base (the log path's own parent, which is
    already instance-scoped — per-instance isolation is inherited, never hardcoded). Returns
    ``None`` when the path is empty or nothing references it, so callers fall back to the
    legacy basename join. Never raises. This is the shared primitive behind
    ``snapshot._session_id_for_log_path`` and the reattach metadata hydrate.

    Resolution order (fast first): the manifest named ``<stem>.session.json`` whose
    ``active_log_path`` points at this log (the common case — session_id == the active log's
    filename stem), else a scan for a manifest whose ``active_log_path`` references this log (the
    post-rotation case, where the active log's stem differs from the immutable session_id).
    """
    if not log_path:
        return None
    try:
        lp = Path(log_path)
        target_name = os.path.normcase(lp.name)
        if not target_name:
            return None
        sessions_dir = session_files_dir_for_log_dir(lp.parent)
        # Fast path: manifest co-located under its own session_id (== active log stem), pointing
        # at this log. Hits whenever the log has not been rotated.
        sf = load_session_file(session_file_path(sessions_dir, lp.stem))
        if _manifest_references_log(sf, target_name):
            return sf
        # Rotated: active log's stem differs from the immutable session_id, so the manifest lives
        # under the original id and reaches here via active_log_path.
        if not sessions_dir.is_dir():
            return None
        for cand in sessions_dir.glob('*.session.json'):
            c = load_session_file(cand)
            if _manifest_references_log(c, target_name):
                return c
        return None
    except Exception:  # best-effort identity resolution — never abort capture/load
        return None
