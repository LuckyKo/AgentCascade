"""
Agent Instance Logger — Persistent JSONL logging for agent sessions.

Each agent instance gets its own timestamped log file that records
metadata and all messages (including tool calls and results).

Ported from agent_logger.py for the new unified architecture.
Writes to Layer 1 (JSONL file). The pool owns Layer 2 (in-memory working set).
"""

import datetime
import itertools
import json
import os
import shutil
import threading
import time
from typing import Any, Dict, List, Optional, Union

from agent_cascade import settings
from agent_cascade.agent_identity import strip_birth_stamp
from agent_cascade.log import logger
from agent_cascade.prompts.dna import COMPRESSION_MARKER

# ── Timestamp uniqueness guarantee ──────────────────────────────────────────────
# Module-level counter to ensure unique timestamps even under rapid calls.
# datetime.now().isoformat() can produce identical values within the same microsecond.
_timestamp_counter = 0
_timestamp_lock = threading.Lock()

# Shrink-guard threshold for rewrite_log_with_history(). A rewrite is refused when the
# incoming history is smaller than this fraction of the tracked working set. Catches
# catastrophic loss (>50% reduction); legitimate trims like edit/delete stay below it.
_SHRINK_GUARD_RATIO = 0.5


def is_sealed_chapter(path: str) -> bool:
    """Return True iff ``path`` is a sealed chapter log (BUG_0472 P0).

    A sealed chapter is an ordinary top-level log file in the logs dir,
    distinguished from a live session log SOLELY by its line-1 metadata
    carrying ``sealed: true`` (plus ``chapter_of``). Any I/O or parse error
    means "not a sealed chapter" — callers must never mistake an unreadable
    or missing file for history.
    """
    try:
        with open(path, 'r', encoding='utf-8') as f:
            first_line = f.readline().strip()
        if not first_line:
            return False
        line1 = json.loads(first_line)
        return bool(line1.get('metadata', {}).get('sealed'))
    except Exception:
        return False


def _next_unique_timestamp() -> str:
    """Generate a strictly increasing timestamp string (microsecond resolution + monotonic counter).

    Guarantees uniqueness across rapid successive calls by appending an incrementing
    counter to the base ISO timestamp when collisions would occur.
    Safe against second/minute/hour rollover at boundaries (e.g., 59→60).
    """
    with _timestamp_lock:
        global _timestamp_counter
        ts = datetime.datetime.now()
        # Use counter as an offset to guarantee uniqueness
        microsecond = (ts.microsecond + _timestamp_counter) % 1_000_000
        if microsecond < ts.microsecond and _timestamp_counter > 0:
            # Overflow occurred - bump by one second using timedelta (safe at boundaries)
            ts = ts.replace(microsecond=microsecond) + datetime.timedelta(seconds=1)
        else:
            ts = ts.replace(microsecond=microsecond)
        _timestamp_counter += 1
    return ts.isoformat()


def _next_unique_filename_stamp() -> str:
    """Filename-safe timestamp guaranteed distinct from any sibling minted in the same second.

    Reuses ``_next_unique_timestamp``'s monotonic microsecond guarantee, then formats to the
    on-disk log filename pattern. Including microseconds keeps two loggers for the same
    ``(agent_class, instance_name)`` started in the same second from colliding on the path.
    """
    ts = datetime.datetime.fromisoformat(_next_unique_timestamp())
    return ts.strftime('%Y%m%d_%H%M%S%f')


class AgentInstanceLogger:
    """Handles persistent logging for an agent instance.

    Writes to a JSONL file per instance. The pool owns the in-memory working set
    (AgentInstance.conversation), so this logger only writes to disk and syncs via
    update_history() after compression/rollback events.
    """

    def __init__(self,
                 agent_class: str,
                 instance_name: str,
                 log_dir: str,
                 base_metadata: Optional[Dict] = None,
                 log_path: Optional[str] = None,
                 operation_manager=None,
                 api_router=None):
        self.agent_class = (agent_class or '').strip().lower()  # Normalize for case-insensitive tracking
        self.instance_name = instance_name
        self.start_time = datetime.datetime.now()

        # Use provided log_path if given, otherwise generate a new timestamped filename
        self._log_path_provided = bool(log_path)  # Track if log_path was externally provided (Fix #2)
        if log_path:
            self.log_path = log_path
        else:
            # Unique even within the same second (legacy same-name roots would otherwise
            # share a file). start_time stays the human-facing timestamp in metadata.
            timestamp = _next_unique_filename_stamp()
            filename = f"{self.agent_class}_{instance_name}_{timestamp}.jsonl"
            self.log_path = os.path.join(log_dir, filename)

        # BUG_0455: the work folders + workspace root are the machine-readable snapshot
        # that lets save/load round-trip per-session work-folder config. They are read
        # from the live operation_manager singleton at creation time (the live source of
        # truth — see engine/helpers._build_session_metadata, which renders the same
        # values into the human-readable '## Session Metadata' block). When no
        # operation_manager is supplied (bare construction / load path, which reuses
        # base_metadata), the defaults below keep working_dir a best-effort fallback and
        # the folder keys empty, so old sessions and folder-less restores stay no-ops.
        _om = operation_manager
        _base_dir = getattr(_om, 'base_dir', None) if _om is not None else None
        _working_dir = str(_base_dir) if _base_dir else (os.getcwd() if hasattr(os, 'getcwd') else 'Unknown')

        # BUG_0456: the per-agent-class endpoint fallback lists (router.agent_priorities:
        # normalized agent_class -> [endpoint_id, ...]) are a global, class-keyed singleton,
        # so a loaded session would otherwise resolve against whatever the global router holds
        # at load time — not the config active when the session was saved. Snapshot the live
        # api_router's map at creation (deep-copied via list(v) so a later mutation of the
        # live router never aliases into this saved dict). When no api_router is supplied
        # (bare construction / the load path, which reuses base_metadata) or the value is not
        # a real dict (a MagicMock double auto-creates a truthy non-dict attribute), the guard
        # below yields {} — so old sessions and snapshot-less restores stay no-ops. The key
        # round-trips back through the base_metadata merge further down.
        _priorities = getattr(api_router, 'agent_priorities', {}) if api_router is not None else {}
        _priorities_snapshot = ({k: list(v) for k, v in _priorities.items()}
                                if isinstance(_priorities, dict) else {})

        self.data = {
            'metadata': {
                'agent_class': self.agent_class,  # Already normalized to lowercase
                'instance_name': instance_name,
                'start_timestamp': self.start_time.isoformat(),
                'last_update': self.start_time.isoformat(),
                'current_log_path': self.log_path,
                'working_dir': _working_dir,  # Workspace root (om.base_dir when available)
                'supervisor': 'System',  # Default supervisor
                'caption': '',  # Session caption (set by compressor; first meaningful one wins)
                'extra_work_folders_ro': [str(p) for p in (getattr(_om, 'extra_work_folders_ro', []) if _om is not None else [])],
                'extra_work_folders_rw': [str(p) for p in (getattr(_om, 'extra_work_folders_rw', []) if _om is not None else [])],
                'agent_priorities_snapshot': _priorities_snapshot,  # BUG_0456: normalized class -> [endpoint ids]
                # BUG_0568: caller-authored base for a bespoke root/job. None here; a bespoke
                # root's get_logger passes it via base_metadata below, which round-trips back
                # through SessionFile.from_metadata so a save→restore cycle keeps the base.
                # Key is always present so chapter rotations (compression) carry it forward.
                'bespoke_base_override': None,
            },
            'history': []
        }

        # Merge base metadata if provided (e.g. from a loaded session)
        if base_metadata:
            for k, v in base_metadata.items():
                self.data['metadata'][k] = v
            if 'original_log_path' not in self.data['metadata'] and 'current_log_path' in base_metadata:
                self.data['metadata']['original_log_path'] = base_metadata['current_log_path']
            # BUG FIX (Bug 3): Re-assert current_log_path after merge so it points to the new copy,
            # not the original file that was overwritten by base_metadata above
            self.data['metadata']['current_log_path'] = self.log_path

        # Display name is persisted alongside the identity so restores and session
        # listings can show a clean label without re-deriving it. Off by default:
        # when the flag is off no new key is written (legacy metadata is untouched).
        display_name = self.data['metadata'].get('display_name')
        if not display_name and settings.ENABLE_STACK_SWAP:
            display_name = strip_birth_stamp(instance_name)
        if display_name:
            self.data['metadata']['display_name'] = display_name

        self._file_handle = None  # Cached file handle to avoid open/write/close per message (Fix #1)
        self._initialized = False  # Belt-and-suspenders guard against duplicate _initial_save() (get_logger lock is primary protection)
        self._file_history_synced = False  # One-shot file sync guard for update_history() — prevents duplicate file loads
        self._write_lock = threading.Lock()  # Lock for read-modify-write operations on JSONL file
        self._atomic_tmp_counter = itertools.count(
        )  # Per-instance counter for unique temp filenames in _atomic_write_lines
        self._initial_save()

    def update_supervisor(self, value: str) -> None:
        """Update the supervisor field in logger metadata (in-memory only).

        The on-disk JSONL first line retains the original value (historically
        accurate — reflects who first spawned this agent). Runtime code reading
        data["metadata"]["supervisor"] gets the current value.
        """
        self.data['metadata']['supervisor'] = value

    def set_caption(self, caption: str) -> None:
        """Set the session caption in logger metadata (in-memory only, first-wins).

        Mirrors update_supervisor(): updates data["metadata"]["caption"] in memory so
        that a subsequent compression rewrite (reset_history(rewrite=True) →
        _sync_marker_single_write) re-emits line 1 with it. No dedicated full-file
        rewrite is triggered here.

        First-meaningful-caption-wins: the field is only set if it is not already
        present/non-empty, so a later compression (or a user-edited value on disk that
        was merged into base_metadata) never clobbers an earlier caption.

        Note the deliberate contrast with update_supervisor(): supervisor is meant to be
        re-assignable (ownership can transfer), so it overwrites; a caption is set once by
        the first compression and should not churn, so it is first-wins. The difference is
        intentional, not an oversight.
        """
        current = self.data['metadata'].get('caption')
        if current:  # already set to a non-empty value — do not clobber
            return
        if caption:
            self.data['metadata']['caption'] = caption

    # ── Chapter rotation (BUG_0472 P0; called only behind settings.LOG_CHAPTERS_ENABLED) ──

    def seal_current_as_chapter(self, chapter_of: Optional[str] = None) -> str:
        """Seal the current log as an immutable chapter (BUG_0472 P0).

        Sets ``sealed: true`` (and ``chapter_of`` when given) in the in-memory
        metadata AND persists the flag to line-1 on disk via a full-file atomic
        rewrite, then flushes and closes the cached handle. NO file move — the
        chapter stays top-level in the logs dir and is distinguished from a
        live session log only by its line-1 ``sealed`` flag (see
        ``is_sealed_chapter``).

        A ``<name>.jsonl.lock`` sibling is held for the duration of the rewrite
        (BUG_0472 plan §P0): log_retention skips locked files, so a sweep can
        never age-pack a log mid-seal.

        Snapshot note: the line-1 rewrite changes bytes INSIDE any pinned snapshot prefix
        (``snapshot.validate_log_reference`` hashes ``bytes[:offset]`` incl. line-1), so a
        state captured against this log before the seal fails validation afterwards. The
        caller retires those pins after rotation (``snapshot.retire_snapshots_for_log``,
        called by ``compression.core._rotate_chaptered_log`` before it repoints the manifest);
        the next capture pins the fresh head, so no stale pin survives a boot scan.

        Raises:
            RuntimeError: if the on-disk seal cannot be persisted — the
                in-memory flags are rolled back so the logger never sits in a
                half-sealed state (memory says sealed, disk says live).

        Returns:
            The (unchanged) log path of the sealed chapter.
        """
        with self._write_lock:
            had_sealed = 'sealed' in self.data['metadata']
            had_chapter_of = 'chapter_of' in self.data['metadata']
            self.data['metadata']['sealed'] = True
            if chapter_of is not None:
                self.data['metadata']['chapter_of'] = chapter_of
            # Close the handle first so the os.replace inside the atomic write
            # cannot hit an open handle on the target (Windows sharing violation).
            self.close()
            lock_path = str(self.log_path) + '.lock'
            try:
                open(lock_path, 'a').close()          # retention skip-marker; removed in finally
                with open(self.log_path, 'r', encoding='utf-8') as f:
                    existing_lines = f.readlines()
                meta_line = json.dumps({'metadata': self.data['metadata']}, ensure_ascii=False) + '\n'
                if not self._atomic_write_lines([meta_line] + existing_lines[1:]):
                    raise OSError('atomic write of the sealed line-1 failed')
            except Exception as e:
                # Roll back the in-memory flags: a failed on-disk seal must not
                # leave is_sealed_chapter() disagreeing with tracked metadata.
                if not had_sealed:
                    self.data['metadata'].pop('sealed', None)
                if not had_chapter_of:
                    self.data['metadata'].pop('chapter_of', None)
                logger.error(f"Failed to seal chapter {self.log_path}: {e}")
                raise RuntimeError(f"Failed to persist sealed flag for {self.log_path}: {e}") from e
            finally:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
            return self.log_path

    def rotate_to_new_log(self, new_log_path: str, new_metadata: Dict, working_set: List) -> bool:
        """Rotate to a fresh working-set log (BUG_0472 P0).

        Single atomic re-point: closes the old handle, swaps ``log_path`` to the
        new head, installs ``new_metadata`` (deep-copied by the CALLER — it
        carries ``original_log_path``, ``l2_spine``, ``caption``, the folder
        snapshots, etc.) with ``current_log_path`` re-asserted, and writes the
        new line-1 metadata followed by the formatted working-set lines via
        ``_atomic_write_lines`` — the same line shape a normal log contains.

        In-memory state is reconciled (``data['history']`` = the formatted
        working set, ``_file_history_synced = True``) so the next
        ``update_history``/FINAL_SYNC sees ``len(history) == len(conversation)``
        and does not re-log the conversation. If the write fails, every
        mutation (path/metadata/_initialized) is rolled back — the logger stays
        on the old log.

        Note: deliberately does NOT go through ``rewrite_log_with_history`` —
        the post-rotation working set is legitimately SMALLER than the tracked
        history, so the shrink guard would refuse it. Do not reuse this method
        as a truncation tool. No ``.jsonl.lock`` sibling is held here: the new
        head is freshly written (retention's freshness guard skips it) and the
        prior log was just sealed under its own lock.

        Returns:
            True on success, False if the atomic write failed.
        """
        with self._write_lock:
            self.close()
            prev_log_path = self.log_path
            prev_metadata = self.data['metadata']
            prev_initialized = self._initialized
            self.log_path = new_log_path
            self.data['metadata'] = new_metadata
            # Re-assert after the caller-supplied merge, mirroring the __init__
            # base_metadata path (Bug 3): the dict may carry the OLD path.
            self.data['metadata']['current_log_path'] = new_log_path
            self._initialized = True
            try:
                formatted_msgs = [self._format_message(m) for m in working_set]
                lines = [json.dumps({'metadata': self.data['metadata']}, ensure_ascii=False) + '\n']
                for msg in formatted_msgs:
                    lines.append(json.dumps(msg, ensure_ascii=False) + '\n')
                if not self._atomic_write_lines(lines):
                    raise OSError('atomic write of the rotated log failed')
            except Exception as e:
                # Roll back to the pre-rotation state so a failed write leaves
                # the logger on its old log rather than a half re-point.
                self.log_path = prev_log_path
                self.data['metadata'] = prev_metadata
                self._initialized = prev_initialized
                logger.error(f"Failed to rotate agent log to {new_log_path}: {e}")
                return False
            # Mirror what was written to disk (same shape rewrite_log_with_history uses).
            self.data['history'] = formatted_msgs
            self._file_history_synced = True
            return True

    @classmethod
    def copy_session_file(cls, source_path: str, log_dir: str, agent_class: str, instance_name: str) -> str:
        """Copy a session file to a new timestamped location.

        This creates a working copy of an existing session file with a new timestamp,
        preserving the original file intact. Returns the path to the copied file.

        Args:
            source_path: Path to the original session file
            log_dir: Directory where the copy should be created
            agent_class: Normalized agent class name (lowercase)
            instance_name: Agent instance name

        Returns:
            Path to the newly created copy

        Raises:
            FileNotFoundError: If source_path does not exist
        """
        # Guard against missing source file (Fix #3)
        if not os.path.exists(source_path):
            raise FileNotFoundError(f"Source session file not found: {source_path}")

        # Generate a new timestamped filename for this working session
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        new_filename = f"{agent_class}_{instance_name}_{timestamp}.jsonl"
        new_log_path = os.path.join(log_dir, new_filename)
        if os.path.exists(new_log_path):
            counter = 1
            while os.path.exists(new_log_path):
                new_filename = f"{agent_class}_{instance_name}_{timestamp}_{counter}.jsonl"
                new_log_path = os.path.join(log_dir, new_filename)
                counter += 1

        # Copy the original file to the new path (preserves metadata with copy2)
        shutil.copy2(source_path, new_log_path)
        logger.debug(f"Copied session from {source_path} to {new_log_path}")

        return new_log_path

    # ── File handle management ────────────────────────────────────────────

    def _ensure_file(self):
        """Open the log file if it's not already open. Reopens if closed."""
        if self._file_handle is None or self._file_handle.closed:
            self._file_handle = open(self.log_path, 'a', encoding='utf-8')

    # ── Formatting ────────────────────────────────────────────────────────

    def _format_message(self, message: Union[Dict, Any]) -> Dict:
        """Ensure message is a dict and has a timestamp. Returns a copy to avoid mutation.

        CRITICAL DESIGN NOTE — Timestamps as Identity Markers:
        The timestamp field is NOT just metadata; it serves as the PRIMARY KEY for message
        identity in the deduplication logic of update_history(). Two messages with the same
        timestamp are considered the "same slot" and will be treated as an update rather than
        a duplicate. DO NOT remove or randomize timestamps — doing so would break dedup and
        cause message duplication on every sync cycle.
        """
        # Fix #6: Deep copy before mutating to avoid side effects on original Message objects
        if hasattr(message, 'model_dump'):  # For Pydantic-based Message
            msg_dict = message.model_dump()

            # If it already has a timestamp (from a prior call or from constructor), reuse it.
            # Check both the dict and getattr as fallback — Pydantic extra='allow' may store
            # dynamic fields in model_dump but not always as direct attributes.
            ts = msg_dict.get('timestamp') or getattr(message, 'timestamp', None)
            if ts:
                msg_dict['timestamp'] = ts
            else:
                ts = _next_unique_timestamp()
                try:
                    message.timestamp = ts
                except Exception:
                    pass
                msg_dict['timestamp'] = ts

            return msg_dict

        if isinstance(message, dict):
            # Return a copy instead of mutating in-place (Fix #6)
            msg_copy = dict(message)
            if 'timestamp' not in msg_copy:
                msg_copy['timestamp'] = _next_unique_timestamp()
            return msg_copy

        # Fallback for generic objects or Message dataclass
        msg_dict = {}
        # reasoning_blocks: provider encrypted-reasoning blobs (opaque). The Pydantic (model_dump)
        # and dict branches above already carry it; add it here for parity so non-Pydantic message
        # objects don't silently drop the blob. Same for thought_signature (Gemini per-tool-call
        # signature, BUG_0543) — preserve it on the generic-object fallback too.
        for k in ['role', 'content', 'name', 'function_call', 'extra', 'timestamp', 'reasoning_blocks', 'thought_signature']:
            if hasattr(message, k):
                val = getattr(message, k)
                if val is not None:
                    msg_dict[k] = val

        if 'timestamp' not in msg_dict:
            ts = _next_unique_timestamp()
            msg_dict['timestamp'] = ts
            try:
                setattr(message, 'timestamp', ts)
            except Exception:
                pass

        if not msg_dict and isinstance(message, str):
            msg_dict = {'role': 'unknown', 'content': message, 'timestamp': _next_unique_timestamp()}

        return msg_dict

    # ── File I/O ──────────────────────────────────────────────────────────

    def _append_line(self, data: Dict):
        """Append a single JSON line to the log file (uses cached file handle).

        Thread-safety: acquires _write_lock so appends serialize with the rewrite paths
        (_sync_marker_single_write / _consolidate_markers_in_jsonl / rewrite_log_with_history),
        which close the cached handle and atomically replace the file. Without this lock an
        in-flight append can hit a closed handle ("write to closed file") or race the
        os.replace, silently dropping messages (BUG_0007).
        """
        with self._write_lock:
            try:
                self._ensure_file()
                self._file_handle.write(json.dumps(data, ensure_ascii=False) + '\n')
                self._file_handle.flush()  # Flush for durability — prevents data loss on crash
            except Exception as e:
                logger.error(f"Failed to append to agent log {self.log_path}: {e}")
                self._file_handle = None  # Invalidate so _ensure_file reopens clean next time

    def _atomic_write_lines(self, lines: List[str]) -> bool:
        """Atomically replace the log file with `lines`.

        Writes to a temp file in the same directory, then os.replace() onto the target.
        A crash or disk-full mid-write leaves the previous file intact (no truncation).
        Returns True on success, False on error.
        """
        # Unique per-call temp name (pid + thread id + counter) to avoid cross-thread
        # collisions when multiple threads rewrite the same file concurrently.
        tmp_path = f"{self.log_path}.{os.getpid()}.{threading.get_ident()}.{next(self._atomic_tmp_counter)}.tmp"
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                f.writelines(lines)
                f.flush()
                os.fsync(f.fileno())
            # Retry os.replace: on Windows a transient lock (e.g. the just-closed handle not
            # fully released, or an antivirus scan) makes replace raise WinError 5/32.
            # A bounded retry avoids aborting the rewrite and leaving stale state.
            for attempt in range(10):
                try:
                    os.replace(tmp_path, self.log_path)
                    return True
                except OSError:
                    if attempt < 9:
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    raise
        except Exception as e:
            logger.error(f"Atomic write failed for {self.log_path}: {e}")
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return False

    def _initial_save(self):
        """Write metadata as the first line. Guard against duplicate calls,
        and also check if file already has metadata from another logger instance.

        Thread-safety note: The primary protection against duplicate writes is the
        LoggerManager._lock which protects get_logger() calls. This method provides
        a secondary defense for edge cases where multiple instances might access the same file.
        The file-read-then-write sequence is not atomic, but race conditions are unlikely
        in practice since the composite key cache ensures only one logger instance per (instance_name, agent_class).

        When log_path was externally provided (session load scenario), skip writing metadata here
        as reset_history(rewrite=True) will handle it. This avoids redundant I/O. (Fix #2)
        """
        if self._initialized:
            return

        # Skip initial save when log_path was externally provided (session load path)
        # The caller will handle file initialization via reset_history/rewrite
        if getattr(self, '_log_path_provided', False):
            self._initialized = True
            return

        # Defensive check: if file already exists with metadata on first line, skip writing
        if os.path.exists(self.log_path):
            try:
                with open(self.log_path, 'r') as f:
                    first_line = f.readline().strip()
                    if first_line:
                        first_data = json.loads(first_line)
                        if 'metadata' in first_data:
                            self._initialized = True
                            return
            except Exception:
                # Corrupted file — remove it so we start fresh instead of appending to garbage
                try:
                    os.remove(self.log_path)
                except OSError:
                    pass

        self._append_line({'metadata': self.data['metadata']})
        self._initialized = True
        # Session-file manifest (BUG_0473 P0, unconditional since BUG_0476): mint alongside the
        # freshly created log. This runs only on the creation path — the two early-returns above
        # (externally-provided log_path, or a file that already has line-1 metadata) never reach
        # here, so a reused/loaded log can never orphan a manifest.
        self._mint_session_file()

    def _mint_session_file(self) -> None:
        """Write ``sessions/<stem>.session.json`` for this freshly created log (best-effort).

        The manifest is the single source of truth for identity + log pointers; the line-1
        ``metadata`` just written is the legacy mirror. ``session_id`` is the immutable log filename
        stem, ``active_log_path`` is this logger's path, and identity/metadata are seeded from
        ``self.data['metadata']`` via ``SessionFile.from_metadata``. The dir comes from the
        already-resolved (instance-scoped) log dir, so isolation is inherited. Never raises: a
        manifest failure must not abort session creation (the log is already usable).
        """
        try:
            from pathlib import Path
            from agent_cascade.session_file import (
                SessionFile,
                locked_session_rmw,
                session_files_dir_for_log_dir,
                write_session_file,
            )
            # Invariant: creation-time base_metadata MUST carry parent_instance for any
            # subagent (root == absent/empty); a future subagent-creating get_logger site
            # that omits it would silently mint a subagent manifest here.
            if self.data['metadata'].get('parent_instance'):
                return            # subagent → do not mint a session file (BUG_0478 root-only)
            log_path = Path(self.log_path)
            manifest = SessionFile.from_metadata(
                session_id=log_path.stem,
                metadata=self.data['metadata'],
                active_log_path=self.log_path,
            )
            sessions_dir = session_files_dir_for_log_dir(log_path.parent)

            def _rmw():
                # BUG_0483 A7 (§9.5): the mint runs under the sessions-dir lock so it
                # cannot interleave with a concurrent manifest RMW on the same dir.
                write_session_file(manifest, sessions_dir)

            locked_session_rmw(sessions_dir, _rmw)
        except Exception as e:
            logger.warning(f"Session-file mint (non-critical) for {self.instance_name}: {e}")

    def update_timestamp(self):
        """Update the last_update metadata timestamp."""
        self.data['metadata']['last_update'] = datetime.datetime.now().isoformat()

    # ── Core logging operations ───────────────────────────────────────────

    def log_message(self, message: Any):
        """Append a single message to history and file."""
        self.update_timestamp()
        formatted_msg = self._format_message(message)

        self.data['history'].append(formatted_msg)
        self._append_line(formatted_msg)

    # ── History loading from disk ─────────────────────────────────────────

    def load_history_from_file(self):
        """Load existing message history from the JSONL file into in-memory data["history"].

        Called during session restore to ensure the logger's in-memory state matches
        what's already persisted on disk. This prevents double-logging when initial
        messages are re-added to the conversation.

        The JSONL format is:
          - Line 1: metadata dict (has "metadata" key) — skip this
          - Lines 2+: message dicts — load these into data["history"]
        """
        # FIX #1: Clear history before loading to prevent duplication if called twice
        self.data['history'] = []

        if not os.path.exists(self.log_path):
            return

        try:
            with open(self.log_path, 'r', encoding='utf-8') as f:
                lines = f.readlines()

            for line in lines[1:]:  # Skip metadata line
                line = line.strip()
                if not line:
                    continue
                try:
                    msg_dict = json.loads(line)
                    # FIX #2: Ensure msg_dict is actually a dict before checking keys
                    if isinstance(
                            msg_dict, dict
                    ) and 'metadata' not in msg_dict and 'event' not in msg_dict:  # Only load message dicts, skip metadata lines, event entries, and non-dict JSON values
                        self.data['history'].append(msg_dict)
                except json.JSONDecodeError:
                    logger.warning(f"Skipping malformed JSON line in {self.log_path} — data may be incomplete")
                    continue  # Skip malformed lines
        except OSError as e:
            logger.warning(f"Could not read log file {self.log_path} during sync: {e}. "
                           'History may be out of sync, potentially causing duplicate appends.')
            pass  # File disappeared or unreadable — stay with empty history

    def get_full_history(self) -> List[Dict]:
        """Return a fresh copy of ALL messages currently on disk (full history).

        Design doc §5.2: the JSONL file retains FULL history, including raw messages the
        trimmed pool working set has already summarized away. This accessor reads that full
        on-disk list WITHOUT mutating data["history"] (unlike load_history_from_file), so
        callers such as the UI delete/edit handlers can operate on the complete record and
        rewrite from it — instead of clobbering the file with the smaller trimmed pool.

        Returns:
            A new list of message dicts in file order (metadata/event lines excluded).
            Empty list if the file is missing or unreadable.
        """
        result: List[Dict] = []
        if not self.log_path or not os.path.exists(self.log_path):
            return result

        with self._write_lock:  # consistent read with rewrite paths (Fix BUG_0007)
            try:
                with open(self.log_path, 'r', encoding='utf-8') as f:
                    lines = f.readlines()
            except OSError as e:
                logger.warning(f"Could not read log file {self.log_path} in get_full_history: {e}")
                return result

        for line in lines[1:]:  # Skip metadata line
            line = line.strip()
            if not line:
                continue
            try:
                msg_dict = json.loads(line)
                if isinstance(msg_dict, dict) and 'metadata' not in msg_dict and 'event' not in msg_dict:
                    result.append(msg_dict)
            except json.JSONDecodeError:
                logger.warning(f"Skipping malformed JSON line in {self.log_path} — data may be incomplete")
                continue
        return result

    # ── Compression marker insertion ───────────────────────────────────────────────

    def insert_compression_marker(self, summary_msg: Any, tail_count: int):
        """DEPRECATED: Insert a compression marker into the log.

        This method is now a no-op placeholder. Actual logger synchronization
        after compression is handled by CompressionHandler._sync_logger_after_compression()
        which calls reset_history(conv, rewrite=True) for all compression paths.

        Kept for backward compatibility but no longer called in production code.

        Args:
            summary_msg: The compression summary message (unused).
            tail_count: Number of tail messages (unused).
        """
        pass  # Deprecated - logger sync now handled by handler.py

    # ── History sync ──────────────────────────────────────────────────────

    def update_history(self, history: List[Any]):
        """Additive sync for persistent logs (JSONL).

        Only appends new messages found in `history` that aren't in the log yet.
        Handles context compression by identifying the most advanced sync point.

        CRITICAL DESIGN NOTE — Timestamp Identity Matching:
        Deduplication uses timestamps as the primary matching key. When a message from
        `history` has the same timestamp as the next expected entry in self.data["history"],
        it's treated as an UPDATE to that slot (content may differ) rather than a new message.
        This is intentional: timestamps are assigned at message creation time and persist
        across pool mutations. DO NOT change this matching logic without ensuring the logger
        sync after compression events also uses timestamp-based identity.
        """
        # FIX: Always load from file when _file_history_synced=False (not just when memory is empty).
        # This prevents stale comparison baseline after compression.
        if not self._file_history_synced and os.path.exists(self.log_path):
            self.load_history_from_file()
            self._file_history_synced = True

        # Update timestamp AFTER sync check to avoid misleading metadata when no writes occur
        self.update_timestamp()

        old_history = self.data['history']
        last_match_in_log = -1
        needs_rewrite = False

        # Robust comparison helper — defined outside loop to avoid redefinition on each iteration (Fix #6)
        def normalize(v):
            if v is None:
                return ''
            if isinstance(v, dict):
                try:
                    return json.dumps(v, sort_keys=True, ensure_ascii=False).strip()
                except Exception:
                    return str(v).strip()
            return str(v).replace('\r\n', '\n').strip()

        # Surgical Merge: Identify gaps, insertions, and UPDATES
        buffer = []
        for i, msg in enumerate(history):
            formatted = self._format_message(msg)

            # Search for this message in the log
            found_idx = -1
            start_search = last_match_in_log + 1

            # Check if it's an UPDATE to the very next message in log
            if start_search < len(old_history):
                potential_match = old_history[start_search]

                # Use timestamp as a reliable identifier for the same slot
                same_slot = False
                if potential_match.get('timestamp') == formatted.get('timestamp'):
                    same_slot = True
                elif (potential_match.get('role') == formatted.get('role') and
                      potential_match.get('name') == formatted.get('name')):
                    # Fallback for messages without timestamps
                    old_c = str(potential_match.get('content', ''))
                    new_c = str(formatted.get('content', ''))
                    if COMPRESSION_MARKER in old_c and COMPRESSION_MARKER in new_c:
                        same_slot = True
                    elif normalize(old_c) == normalize(new_c):
                        same_slot = True

                if same_slot:
                    if (normalize(potential_match.get('content')) != normalize(formatted.get('content')) or
                            normalize(potential_match.get('reasoning_content')) != normalize(
                                formatted.get('reasoning_content')) or normalize(
                                    potential_match.get('function_call')) != normalize(formatted.get('function_call'))):
                        # CONTENT CHANGED (Manual Edit)
                        old_history[start_search] = formatted
                        needs_rewrite = True

                    found_idx = start_search

            # If not an immediate update, search forward for a match
            if found_idx == -1:
                for j in range(start_search, len(old_history)):
                    potential_match = old_history[j]
                    if (potential_match.get('role') == formatted.get('role') and
                            normalize(potential_match.get('content')) == normalize(formatted.get('content')) and
                            normalize(potential_match.get('name')) == normalize(formatted.get('name')) and
                            normalize(potential_match.get('reasoning_content')) == normalize(
                                formatted.get('reasoning_content')) and normalize(
                                    potential_match.get('function_call')) == normalize(formatted.get('function_call'))):
                        found_idx = j
                        break

            if found_idx != -1:
                # We found a match (or an update slot)!
                if buffer:
                    if found_idx > last_match_in_log + 1:
                        insert_pos = found_idx
                        logger.info(f"Logger [{self.instance_name}]: Compression detected — "
                                    f"inserting {len(buffer)} message(s) into log at gap boundary index {insert_pos}.")
                    else:
                        insert_pos = last_match_in_log + 1
                        logger.info(f"Logger [{self.instance_name}]: Surgically inserting "
                                    f"{len(buffer)} messages into log at index {insert_pos}.")
                    self.data['history'] = old_history[:insert_pos] + buffer + old_history[insert_pos:]
                    old_history = self.data['history']
                    found_idx += len(buffer)
                    buffer = []
                    needs_rewrite = True

                last_match_in_log = found_idx
            else:
                # No match found yet, add to buffer
                buffer.append(formatted)

        # Any remaining messages in buffer are truly new tail messages
        if buffer:
            for msg in buffer:
                old_history.append(msg)
                if not needs_rewrite:
                    self._append_line(msg)

        if needs_rewrite:
            self.rewrite_log_with_history(old_history, caller='update_history')

    def sync_tracked_history(self, messages: List[Any], caller: str = 'sync') -> None:
        """Set ``data['history']`` to the formatted form of *messages* WITHOUT touching the file.

        The on-disk log is already authoritative here (it holds the full history), so only the
        in-memory tracked count must be reconciled with the rebuilt conversation. FINAL_SYNC
        (run_loop.py) compares ``len(data['history'])`` against ``len(instance.conversation)``
        and re-logs ``conv[already_logged_count:]`` whenever tracked history is short. A fresh
        logger installed during a restart/reattach starts with empty tracked history, so without
        this call FINAL_SYNC re-logs the entire (possibly 12K-message) conversation on every
        turn — a huge per-turn I/O op that also compounds the JSONL unboundedly. The
        reattach path materialises the log on disk (copy + provenance event) and rebuilds the
        conversation, so the in-memory view must be told to match.

        ``load_session_from_log`` does NOT use this — it already syncs tracked history via
        ``rewrite_log_with_history()`` (which sets both ``data['history']`` and the file).
        """
        with self._write_lock:
            self.data['history'] = [self._format_message(m) for m in messages]
            # Mark synced so a later update_history() does not reload the file over our
            # authoritative in-memory copy (the file already contains these messages).
            self._file_history_synced = True

    # ── History reset / rewrite ────────────────────────────────────────────────────

    def rewrite_log_with_history(self,
                                 new_history: List[Any],
                                 allow_shrink: bool = False,
                                 caller: str = 'unknown') -> bool:
        """Rewrite the log file from scratch with a complete history.

        SRP: Session load rewriting — writes the full message list as-is.
        No marker detection, deduplication, or mirrored position logic.
        Used when the caller already has the definitive history (session load,
        edit, delete, retry-trim operations).

        SHRINK GUARD: By default this method REFUSES to replace the tracked history with a
        list smaller than _SHRINK_GUARD_RATIO of it (silent data loss from writing a
        shrunken in-memory state over a larger tracked set). Callers that intentionally
        shrink (e.g. user delete) must pass allow_shrink=True.

        Thread-safety: Uses self._write_lock for the read-modify-write of the file,
        consistent with _consolidate_markers_in_jsonl().

        Args:
            new_history: Complete list of messages to write to the log file.
            allow_shrink: If True, permit writing a much smaller history than what is
                currently tracked. Default False (protects against accidental loss).
            caller: Name of the calling function, used only in diagnostic log messages.

        Returns:
            True on success, False on error or if the shrink guard aborted the write.
        """
        with self._write_lock:
            # Close cached handle before overwriting (Fix #1)
            if self._file_handle and not self._file_handle.closed:
                self._file_handle.flush()
                self._file_handle.close()
            self._file_handle = None

            # Shrink guard — abort if this would drastically reduce the TRACKED history
            # (the count-based delta-sync cursor). Baseline is len(self.data["history"]),
            # which — after the session-load/reattach reconcile (sync_tracked_history) and
            # FINAL_SYNC — tracks the FULL RAW LOG, the same superset the JSONL file
            # retains, not a trimmed working set. The incoming new_history shares that
            # raw-log basis, so the comparison is like-for-like: a legitimate session-load
            # rewrite passes the full raw log and is accepted, while a real data-loss signal
            # (incoming far smaller than what we last tracked) is caught. Comparing against
            # the retained-file line count would wrongly reject legitimate rewrites.
            prev_tracked = len(self.data['history'])
            new_count = len(new_history)
            if (not allow_shrink and prev_tracked > 0 and new_count < prev_tracked * _SHRINK_GUARD_RATIO):
                logger.critical(f"SHRINK GUARD: rewrite_log_with_history REFUSED for {self.log_path} "
                                f"(caller={caller}). Incoming history has {new_count} messages but the "
                                f"tracked history holds {prev_tracked}. Writing would discard "
                                f"{prev_tracked - new_count} tracked messages. Pass allow_shrink=True "
                                f"to override.")
                return False

            try:
                formatted_msgs = [self._format_message(m) for m in new_history]

                # Write metadata header + all messages
                lines = [json.dumps({'metadata': self.data['metadata']}, ensure_ascii=False) + '\n']
                for msg in formatted_msgs:
                    lines.append(json.dumps(msg, ensure_ascii=False) + '\n')

                # Byte-equal short-circuit: when the on-disk file already matches the
                # serialized content, skip the atomic write to preserve mtime and the
                # KV-cache stable prefix. A byte-identical file can never lose data,
                # so the shrink guard is irrelevant here.
                #
                # Read in text mode so the comparison is immune to the platform
                # line-ending difference (the file is written in text mode; on
                # Windows that yields \r\n, while the in-memory lines use \n).
                new_text = ''.join(lines)
                if self.log_path and os.path.isfile(self.log_path):
                    try:
                        with open(self.log_path, 'r', encoding='utf-8') as f:
                            if f.read() == new_text:
                                self.data['history'] = formatted_msgs
                                self._file_history_synced = True
                                logger.debug(
                                    f"Skipped rewrite of {self.log_path}: "
                                    f"content unchanged (caller={caller}).")
                                return True
                    except OSError:
                        pass  # fall through to the write path

                # Atomic write — temp file + os.replace() prevents partial-write corruption.
                if not self._atomic_write_lines(lines):
                    return False

                self._file_handle = None  # Invalidate so _ensure_file reopens clean after overwrite
                logger.info(f"Rewrote agent log {self.log_path} with {len(formatted_msgs)} messages (caller={caller}).")
            except Exception as e:
                logger.error(f"Failed to rewrite agent log {self.log_path}: {e}")
                return False

            # Update internal tracking — mirror what was written to disk.
            # After rewrite, logger history is the single source of truth for this session.
            self.data[
                'history'] = formatted_msgs  # Use already-formatted list from above (avoids re-formatting which can assign new timestamps)
            self._file_history_synced = True  # Prevent unnecessary file reload on next update_history()

            return True

    def _sync_marker_single_write(self, new_pool_state: List[Any]) -> bool:
        """Single-write marker insertion for reset_history(rewrite=True).

        Design doc §5.2: JSONL retains FULL history (discarded messages preserved).
        Pool is trimmed smaller after compression. This method reads the existing
        JSONL from disk, finds the new marker in pool state, and inserts it at a
        position mirroring its tail offset. ONE file write. No overwrite-then-readback.

        Args:
            new_pool_state: Trimmed pool working set containing the new compression marker.

        Returns:
            True on success, False on error.
        """
        # Thread-safety: read-modify-write of the JSONL file under _write_lock,
        # consistent with _consolidate_markers_in_jsonl().
        with self._write_lock:
            # Close cached handle before writing (Fix #1)
            if self._file_handle and not self._file_handle.closed:
                self._file_handle.flush()
                self._file_handle.close()
                self._file_handle = None

            from agent_cascade.llm.schema import USER as USER_ROLE

            try:
                # ── Read existing log messages from disk (full history) ──
                if not self.log_path or not os.path.exists(self.log_path):
                    logger.debug(f"Log file missing for {self.instance_name} ({self.log_path}) — "
                                 f"writing pool state directly.")
                    existing_msgs = []
                else:
                    # Read existing log messages from disk (full history)
                    existing_msgs = []
                    with open(self.log_path, 'r', encoding='utf-8') as f:
                        for line_num, line in enumerate(f, 1):
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                item = json.loads(line)
                                if isinstance(item, dict) and 'metadata' not in item and 'event' not in item:
                                    existing_msgs.append(item)
                            except json.JSONDecodeError:
                                logger.debug(f"Skipping corrupted JSONL line {line_num} in {self.log_path}: "
                                             f"'{line[:60]}...'")

                # ── Find the LAST (newest) compression marker in pool state ──
                last_marker_idx = -1
                for i in range(len(new_pool_state) - 1, -1, -1):
                    msg = new_pool_state[i]
                    role = msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
                    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
                    if role == USER_ROLE and isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
                        last_marker_idx = i
                        break

                # ── Build result messages ──
                # Design §5.2: Insert marker at mirrored position, keep all originals (full history retention).
                if last_marker_idx >= 0:
                    actual_tail_count = len(new_pool_state) - last_marker_idx - 1
                    formatted_marker = self._format_message(new_pool_state[last_marker_idx])

                    insert_pos = max(0, len(existing_msgs) - actual_tail_count)

                    # Dedup guard: skip if marker already in file (idempotent no-op)
                    marker_already_in_file = any(
                        isinstance(m.get('content', ''), str) and m['content'] == formatted_marker['content']
                        for m in existing_msgs)

                    if marker_already_in_file:
                        result_msgs = list(existing_msgs)
                    else:
                        # Design §5.2: Insert marker at insert_pos, keep all original messages (tail already in file)
                        result_msgs = existing_msgs[:insert_pos] + [formatted_marker] + existing_msgs[insert_pos:]
                elif new_pool_state:
                    # No markers in pool — use pool state as-is (session load path)
                    result_msgs = [self._format_message(m) for m in new_pool_state]
                else:
                    # Both empty or no marker — just write what we have
                    if existing_msgs and not new_pool_state:
                        result_msgs = [self._format_message(m) for m in existing_msgs]
                    else:
                        result_msgs = []

                # ── Single write to disk ──
                lines = [json.dumps({'metadata': self.data['metadata']}, ensure_ascii=False) + '\n']
                for msg in result_msgs:
                    lines.append(
                        json.dumps(msg if isinstance(msg, dict) else self._format_message(msg), ensure_ascii=False) +
                        '\n')

                # Fix 4: atomic write — temp file + os.replace() prevents partial-write corruption.
                if not self._atomic_write_lines(lines):
                    return False

                self._file_handle = None
                logger.info(f"Synced compression marker in {self.log_path} ({len(result_msgs)} messages).")

                # Update internal tracking — pool state (active set) for in-memory history
                self.data['history'] = [self._format_message(msg) for msg in new_pool_state]
                self._file_history_synced = True

                return True
            except Exception as e:
                logger.error(f"Failed to sync compression marker for {self.log_path}: {e}")
                return False

    def _consolidate_markers_in_jsonl(
        self,
        new_pool_state: List[Any],
    ) -> bool:
        """Surgically update JSONL for hierarchical consolidation.

        Reads existing JSONL, removes intermediate marker lines (M1..M6),
        and replaces the first consolidated marker with the new L2 marker.
        Preserves all raw message segments (including previously discarded ones).

        Design doc §5.2 rule: JSONL retains FULL history. Consolidation only removes
        redundant marker messages, not raw content between them.

        Thread-safety: Uses self._write_lock for atomic read-modify-write.

        Args:
            new_pool_state: New pool working set after consolidation.

        Returns:
            True on success, False on error.
        """
        from agent_cascade.compression.helpers import filter_jsonl_for_consolidation

        with self._write_lock:
            # Close cached handle before writing
            if self._file_handle and not self._file_handle.closed:
                self._file_handle.flush()
                self._file_handle.close()
                self._file_handle = None

            from agent_cascade.llm.schema import USER as USER_ROLE

            try:
                # Read existing log messages from disk (full history)
                if not self.log_path or not os.path.exists(self.log_path):
                    logger.debug(f"Log file missing for {self.instance_name} — writing pool state directly.")
                    existing_msgs = []
                else:
                    existing_msgs = []
                    with open(self.log_path, 'r', encoding='utf-8') as f:
                        for line_num, line in enumerate(f, 1):
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                item = json.loads(line)
                                if isinstance(item, dict) and 'metadata' not in item and 'event' not in item:
                                    existing_msgs.append(item)
                            except json.JSONDecodeError:
                                logger.debug(f"Skipping corrupted JSONL line {line_num} in {self.log_path}")

                # Find the new L2 marker in pool state (it's at position 0 among markers in new state)
                new_marker_msg = None
                for msg in new_pool_state:
                    role = msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
                    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
                    if role == USER_ROLE and isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
                        new_marker_msg = self._format_message(msg)
                        break

                if not new_marker_msg:
                    logger.warning(
                        f"No compression marker found in pool state for consolidation sync — "
                        f"skipping JSONL update. Pool is authoritative; JSONL will be corrected on next compression.")
                    return False

                # Identify which marker in JSONL corresponds to the last (newest) marker in pool state.
                # The newest L1 marker may not yet be in the JSONL (written later by reset_history).
                last_pool_marker_content = None
                for msg in reversed(new_pool_state):
                    role = msg.get('role', '') if isinstance(msg, dict) else getattr(msg, 'role', '')
                    content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
                    if role == USER_ROLE and isinstance(content, str) and content.startswith(COMPRESSION_MARKER):
                        last_pool_marker_content = content
                        break

                last_jsonl_marker_idx = -1
                if last_pool_marker_content is not None:
                    for i in range(len(existing_msgs) - 1, -1, -1):
                        file_content = existing_msgs[i].get('content', '')
                        if isinstance(file_content, str) and file_content == last_pool_marker_content:
                            last_jsonl_marker_idx = i
                            break

                # Use shared consolidation filtering strategy
                result_msgs, markers_removed = filter_jsonl_for_consolidation(existing_msgs, new_marker_msg,
                                                                              last_jsonl_marker_idx)

                # Single write to disk
                lines = [json.dumps({'metadata': self.data['metadata']}, ensure_ascii=False) + '\n']
                for msg in result_msgs:
                    lines.append(
                        json.dumps(msg if isinstance(msg, dict) else self._format_message(msg), ensure_ascii=False) +
                        '\n')

                # Fix 4: atomic write — temp file + os.replace() prevents partial-write corruption.
                if not self._atomic_write_lines(lines):
                    return False

                self._file_handle = None
                logger.info(f"Consolidation JSONL sync for {self.instance_name}: "
                            f"{len(existing_msgs)} → {len(result_msgs)} messages in file, "
                            f"{markers_removed} intermediate markers removed")

                # Update internal tracking — pool state for in-memory history
                self.data['history'] = [self._format_message(msg) for msg in new_pool_state]
                self._file_history_synced = True

                return True

            except Exception as e:
                logger.error(f"Failed to consolidate markers in JSONL for {self.instance_name}: {e}")
                return False

    def reset_history(self, new_history: List[Any], rewrite: bool = False):
        """Update internal tracking after a compression event or manual edit.

        Design doc §5.2 rule (READ IT BEFORE CHANGING THIS!):
          JSONL retains FULL history including discarded messages.
          Pool working set is trimmed smaller. They are NOT in sync.
          Only the tail past the last marker must match exactly.

        If rewrite=True, single operation: read existing JSONL from disk,
        find the new compression marker in pool state, insert it at a position
        mirroring its tail offset — preserving ALL original messages on disk.
        One file write. No overwriting first then reading back.

        Otherwise, appends a compression baseline to the end of the log.
        """
        if rewrite:
            return self._sync_marker_single_write(new_history)

        # Find the summary message in new_history
        summary_msg = None
        idx_in_new = -1
        for i, msg in enumerate(new_history):
            content = msg.get('content', '') if isinstance(msg, dict) else getattr(msg, 'content', '')
            if isinstance(content, str) and '<context_summary>' in content:
                summary_msg = self._format_message(msg)
                idx_in_new = i
                break

        if summary_msg and idx_in_new != -1:
            # Append the compression baseline marker (no event entries — only messages belong in logs)
            # 1. Append the summary message
            self._append_line(summary_msg)

            # 2. Append all messages that follow the summary in the new working set
            for i in range(idx_in_new + 1, len(new_history)):
                self._append_line(self._format_message(new_history[i]))

            logger.info(f"Appended summary baseline and {len(new_history) - 1 - idx_in_new} "
                        f"messages to agent log {self.log_path}.")
        else:
            logger.warning(f"Could not find summary marker in new_history for {self.instance_name}. "
                           f"No baseline appended.")

        # Reset internal tracking to the compressed baseline.
        self.data['history'] = [self._format_message(msg) for msg in new_history]
        return True

    # ── Rollback / truncation ─────────────────────────────────────────────

    def close(self):
        """Flush and close the cached file handle (Fix #1)."""
        if self._file_handle and not self._file_handle.closed:
            try:
                self._file_handle.flush()
                self._file_handle.close()
            except Exception:
                pass  # Best effort flush
            finally:
                self._file_handle = None

    def rollback(self, count: int, soft: bool = False, reason: Optional[str] = None):
        """Rollback the history by popping N messages.

        If soft=False, re-writes the log file (truncates).
        If soft=True, keeps the file intact and pops from in-memory history only.
        """
        if count <= 0:
            return

        # 1. Update physical log file
        if soft:
            # No event entries — just keep the file intact (soft rollback is implicit in file state)
            pass
        else:
            # Close cached handle before truncating (Fix #1)
            if self._file_handle and not self._file_handle.closed:
                self._file_handle.flush()
                self._file_handle.close()
                self._file_handle = None

            try:
                with open(self.log_path, 'r', encoding='utf-8') as f:
                    lines = f.readlines()

                # Make sure we don't pop the metadata line
                if len(lines) > count + 1:
                    lines = lines[:-count]
                else:
                    lines = [lines[0]] if lines else []

                with open(self.log_path, 'w', encoding='utf-8') as f:
                    f.writelines(lines)
            except Exception as e:
                logger.error(f"Failed to rollback agent log {self.log_path}: {e}")

        # 2. Pop from internal history tracking
        for _ in range(count):
            if self.data['history']:
                self.data['history'].pop()
            else:
                break

        # Fix #2: Reset the sync guard flag after file modification (soft=False) so future update_history() calls can properly sync again
        if not soft:
            self._file_history_synced = False

        if soft:
            logger.info(f"Soft rollback of {count} messages for {self.instance_name} recorded in log.")

    def truncate_to(self, target_len: int, soft: bool = False, reason: Optional[str] = None):
        """Truncate the history to a specific target length."""
        current_len = len(self.data['history'])
        if target_len >= current_len:
            return
        self.rollback(current_len - target_len, soft=soft, reason=reason)
