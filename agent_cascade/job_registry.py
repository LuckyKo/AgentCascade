"""Persistent event-job definitions for event-triggered stack swaps (BUG_0377).

A *job* is a named, reusable template that a game controller (or any external
trigger source) can fire: it carries a system prompt, a prompt template, and a
run bound. Firing one parks the interactive session, runs the job on its own
throwaway stack, and restores the session afterwards — see
:func:`agent_cascade.job_driver.run_job`.

Jobs are plain JSON records persisted to ``<log_dir>/jobs.json`` — beside the
``<log_dir>/snapshots`` directory so the two live together and inherit the same
per-instance isolation rules. Writes go through
:func:`agent_cascade.utils.atomic_json.atomic_write_json` and reads through the
tolerant :func:`agent_cascade.session_state_store._read_existing` reader, so a
reader never observes a half-written file and a missing/corrupt file degrades to
an empty registry rather than raising at startup.

Thread-safety: a single :class:`threading.Lock` guards every read-modify-write.
The store is a ``dict`` of ``job_id -> job_def``; ``job_id`` is also the dict key.

Built-in seeding: the lazy ``_ensure_job_registry`` attach seeds a built-in
``quick`` job the first time a pool is attached, so the fastest path exists out
of the box without the user having to register anything. The builtin carries no
custom ``system_prompt`` (empty) — a job run with an empty system prompt builds
the default orchestrator system prompt, so ``/quick`` runs as a full agent.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Dict, Optional

from agent_cascade.log import logger
from agent_cascade.session_state_store import _read_existing
from agent_cascade.settings import EFFORT_LEVELS
from agent_cascade.utils.atomic_json import atomic_write_json

#: Identifier of the built-in quick-answer job (also its dict key).
BUILTIN_QUICK_JOB_ID = 'quick'

#: Default per-job turn bound. ``None`` defers the turn budget to the active effort
#: notch (``settings.effective_turn_cap``); a positive int on the job def overrides it
#: and is clamped down to the notch. A non-positive or non-int value falls back to None.
DEFAULT_JOB_MAX_TURNS = None

#: Pre-BUG_0499 built-in quick-job default, kept only as a one-time migration marker:
#: ``seed_builtins`` rewrites a persisted ``quick`` job whose ``max_turns`` equals this
#: value to ``DEFAULT_JOB_MAX_TURNS`` so legacy installs stop being capped below the notch.
#: Any other explicit value is left untouched, and the rewrite is idempotent.
LEGACY_BUILTIN_QUICK_MAX_TURNS = 8

#: Pre-BUG_0524 built-in quick-job system prompt, kept only as a one-time migration
#: marker: ``seed_builtins`` rewrites a persisted ``quick`` job whose ``system_prompt``
#: equals this legacy text to ``''`` (empty) so the engine loads the selected agent
#: class's soul file instead of a stripped-down generic prompt. Idempotent.
LEGACY_BUILTIN_QUICK_SYSTEM_PROMPT = (
    'You are a quick-answer assistant. Answer the request directly, correctly, '
    'and as briefly as is accurate. Do not ask clarifying questions — give your '
    'best answer now.'
)

#: Default effort notch a job forces for its run. One of ``settings.EFFORT_LEVELS``.
#: 'low' keeps a quick job's turn budget, nesting depth and budgeting tight; the
#: notch itself is enforced engine-side (see ``job_driver.run_job``), so this field
#: is only a pointer onto the existing global effort dial.
DEFAULT_JOB_EFFORT = 'low'

#: Default how-to-deliver mode. 'steer' injects the result into the session the
#: job was triggered from; 'direct' delivers it to the external trigger caller.
#: Delivery is out of scope for v1 (the result is returned synchronously to the
#: caller); the field is stored so a later commit can route on it.
DEFAULT_JOB_DELIVERY_MODE = 'steer'


def build_builtin_quick_job() -> dict:
    """Return a fresh copy of the built-in ``quick`` job definition.

    A new copy is returned on every call so callers never share (and mutate) the
    same dict — the registry stores its own copy on seed.
    """
    return {
        'job_id': BUILTIN_QUICK_JOB_ID,
        # No custom system prompt: an empty prompt makes the engine build the
        # default orchestrator system prompt, so /quick runs as a full agent
        # (all tools/skills) instead of a stripped-down quick-answer assistant.
        'system_prompt': '',
        # The trigger payload for /quick is ``{'text': ...}``; render the raw text
        # rather than a JSON blob of the dict. ``_render_prompt`` expands a dict
        # payload into named fields (so ``{text}`` resolves) plus a ``payload`` JSON
        # fallback for templates that want the whole object.
        'prompt_template': '{text}',
        'max_turns': DEFAULT_JOB_MAX_TURNS,
        'effort': DEFAULT_JOB_EFFORT,
        'delivery_mode': DEFAULT_JOB_DELIVERY_MODE,
        'enabled': True,
    }


class JobRegistry:
    """Persisted ``job_id -> job_def`` store backed by a single JSON file.

    The in-memory map is kept in sync with disk: :meth:`upsert` and
    :meth:`remove` write through; :meth:`load` (re)reads it. A lone lock makes
    concurrent ``upsert`` safe. ``load`` is a pure tolerant reader — it never
    raises and never writes, so callers can probe disk cheaply.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._jobs: Dict[str, dict] = {}

    @property
    def path(self) -> Path:
        """Location of the backing JSON file."""
        return self._path

    def load(self) -> Dict[str, dict]:
        """Re-read jobs.json into memory and return it (a snapshot copy).

        Never raises: a missing or corrupt file yields an empty store. The
        returned dict is a shallow copy so callers cannot mutate the registry's
        live map by accident.
        """
        with self._lock:
            self._jobs = _read_existing(self._path)
            return dict(self._jobs)

    def get(self, job_id: str) -> Optional[dict]:
        """Return a copy of ``job_id``'s definition, or None if unknown."""
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None else None

    def all(self) -> Dict[str, dict]:
        """Return all job definitions as a ``job_id -> copy`` snapshot."""
        with self._lock:
            return {jid: dict(job) for jid, job in self._jobs.items()}

    def upsert(self, job_def: dict) -> Optional[dict]:
        """Insert or replace a job definition and persist. Returns a copy or None.

        Rejects (returns None) a definition without a usable ``job_id``. The
        stored record always carries a non-empty, consistent shape via
        :func:`_normalize_job_def`.
        """
        normalized = _normalize_job_def(job_def)
        if normalized is None:
            logger.debug('[jobs] upsert rejected: missing job_id in %r', job_def)
            return None
        with self._lock:
            self._jobs[normalized['job_id']] = normalized
            self._persist_locked()
            return dict(normalized)

    def remove(self, job_id: str) -> bool:
        """Delete ``job_id`` and persist. Returns True when it existed."""
        with self._lock:
            existed = self._jobs.pop(job_id, None) is not None
            if existed:
                self._persist_locked()
            return existed

    def seed_builtins(self) -> None:
        """Ensure the built-in jobs exist, migrating any stale persisted copy.

        Seeds the built-in only when genuinely absent, so it is cheap to call on
        every attach. When the ``quick`` job already exists it is migrated: a
        legacy default ``max_turns`` (``LEGACY_BUILTIN_QUICK_MAX_TURNS``) is reset
        to the current default (None, defer to the effort notch). Both paths are
        idempotent and other user-owned fields are left untouched.
        """
        with self._lock:
            self._jobs = _read_existing(self._path)  # refresh disk state
            changed = False
            if BUILTIN_QUICK_JOB_ID not in self._jobs:
                self._jobs[BUILTIN_QUICK_JOB_ID] = build_builtin_quick_job()
                changed = True
            else:
                # One-time migration for legacy installs: the built-in quick job used to
                # persist the old int default, which capped runs below the effort notch.
                # Rewrite only that exact legacy value to the current default (None, defer
                # to notch); any other explicit cap is a genuine user choice and stays.
                # Idempotent — once None, the marker no longer matches and never re-fires.
                quick = self._jobs[BUILTIN_QUICK_JOB_ID]
                if quick.get('max_turns') == LEGACY_BUILTIN_QUICK_MAX_TURNS:
                    quick['max_turns'] = DEFAULT_JOB_MAX_TURNS
                    changed = True
                # Pre-BUG_0524: the built-in quick job used to persist a generic
                # "quick-answer assistant" prompt, which prevented the engine from
                # loading the selected agent class's soul file. Reset only that exact
                # legacy text to '' (empty → soul loads); any other user-set prompt stays.
                # Idempotent — once '', the marker no longer matches and never re-fires.
                if quick.get('system_prompt') == LEGACY_BUILTIN_QUICK_SYSTEM_PROMPT:
                    quick['system_prompt'] = ''
                    changed = True
            if changed:
                self._persist_locked()

    def _persist_locked(self) -> None:
        """Write the current map to disk. Caller must hold ``self._lock``."""
        try:
            atomic_write_json(self._path, self._jobs)
        except OSError as exc:
            # A failed write must not corrupt the in-memory view; log and keep
            # serving from memory. disk catches up on the next successful write.
            logger.warning('[jobs] failed to persist %s: %s', self._path, exc)


def _normalize_job_def(job_def: dict) -> Optional[dict]:
    """Coerce a submitted job definition into the canonical stored shape.

    Returns None when there is no usable ``job_id`` (the only hard requirement).
    Missing optional fields take safe defaults; unknown fields are dropped so the
    stored record has one shape. ``max_turns`` is coerced to a positive int, or None
    when absent/invalid/non-positive (None defers the turn budget to the active effort
    notch); ``effort`` to a notch in ``settings.EFFORT_LEVELS`` (unknown -> default notch).
    ``agent_class`` is carried through verbatim (whitespace-stripped, never lower-cased — the
    class name is a case-sensitive lookup key for the soul file and the template registry).
    Absent/empty stores as ``''``, which the run paths treat as "no per-job override" and fall
    through to ``settings.QUICK_JOB_AGENT_CLASS``. The REST layer validates it against
    ``pool.list_agents()`` before it ever reaches here.
    """
    if not isinstance(job_def, dict):
        return None
    job_id = job_def.get('job_id')
    if not isinstance(job_id, str) or not job_id.strip():
        return None
    raw = job_def.get('max_turns')
    try:
        max_turns = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        max_turns = None
    effort = str(job_def.get('effort', DEFAULT_JOB_EFFORT)).strip().lower()
    if effort not in EFFORT_LEVELS:
        effort = DEFAULT_JOB_EFFORT
    return {
        'job_id': job_id.strip(),
        'system_prompt': str(job_def.get('system_prompt', '')),
        'prompt_template': str(job_def.get('prompt_template', '{payload}')),
        'max_turns': max_turns if (max_turns is not None and max_turns > 0) else None,
        'effort': effort,
        'agent_class': str(job_def.get('agent_class') or '').strip(),
        'delivery_mode': str(job_def.get('delivery_mode', DEFAULT_JOB_DELIVERY_MODE)),
        'enabled': bool(job_def.get('enabled', True)),
    }


def jobs_json_path(pool) -> Path:
    """Resolve the instance-scoped jobs file (``<log_dir>/jobs.json``).

    Sits in the per-instance session log dir (``get_session_log_dir``) — since BUG_0478
    the stack envelopes live inside the root session files in that same log dir, so job
    definitions and the states they park/restore stay co-located and share the existing
    per-instance isolation.
    """
    from agent_cascade.instance_id import get_session_log_dir
    return get_session_log_dir(pool) / 'jobs.json'


def _ensure_job_registry(pool) -> JobRegistry:
    """Return the pool's job registry, attaching it on first use.

    Lazily attached so a pool built before the feature is untouched; once created it
    persists on the pool. On first attach the built-in jobs are seeded so ``quick``
    exists.
    """
    reg = getattr(pool, '_job_registry', None)
    if reg is None:
        reg = JobRegistry(jobs_json_path(pool))
        pool._job_registry = reg
        reg.seed_builtins()
    return reg
