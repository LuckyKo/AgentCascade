"""Durable per-destination message outbox.

When ``send_message`` targets a destination that is no longer present in
``pool.instances`` (a reaped / dismissed agent), the message would otherwise be
dropped — no write, no queue, no return-channel. This module persists such a
message to an append-only JSONL file under ``logs/outbox/<sanitized_name>.jsonl``
so a same-named instance can drain it back into its in-memory message queue the
next time it is (re)registered.

Delivery contract:
  * **Write side** (``send_message``): ``record_message`` appends one JSONL line
    (``destination``/``sender``/``text``/``ts``) using a single-line ``O_APPEND``
    write — atomic for a short append on a local filesystem.
  * **Drain side** (``lifecycle_manager.find_or_create_instance``):
    ``drain_into_pool`` atomically renames ``<name>.jsonl`` → ``<name>.jsonl.drained``
    (the consume-once primitive — a concurrent / second drain finds the source
    gone and no-ops, so a message is not double-fired), reads the records, then
    feeds each into ``pool.enqueue_message``.

Delivery semantics: **at-most-once**. The unlink happens before enqueueing, so a
crash between the two can drop the still-un-enqueued remainder rather than replay
it (the rename guarantees no second drain); the only replay window is a failed
unlink on a local filesystem, which is unreachable in practice. Delivery may be
**deferred**: if a name is re-registered and fully drained in the microsecond gap
between ``send_message`` releasing the pool lock and recording, the message waits
for that name's next ``find_or_create_instance``. TTL bounds the wait for a name
that is never recreated.

Bounded staleness: on each append the target file is capped so a name that is
never recreated cannot grow unbounded — a file older than the TTL is dropped
before the new append, and an oversized file is trimmed to its newest lines.

Feature-gated by ``settings.DURABLE_MESSAGE_OUTBOX_ENABLED``. When the flag is
off, no caller in this module is invoked and behavior is unchanged.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

from agent_cascade.log import _AppLoggerProxy
from agent_cascade.steering_provenance import SENDER_KIND_AGENT, enqueue_steering_message

if TYPE_CHECKING:
    from agent_cascade.agent_pool import AgentPool

logger = _AppLoggerProxy()

# ── Tunables ──────────────────────────────────────────────────────────────────
# A destination that is never recreated must not accumulate messages forever:
# any file whose newest write is older than the TTL is considered stale and is
# dropped before the next append; an oversized file is trimmed to its newest
# lines that fit under the byte cap. Both are deliberately coarse (single-file,
# best-effort) to keep the subsystem small.
DEFAULT_TTL_SECONDS: float = 24 * 60 * 60  # 24h
MAX_FILE_BYTES: int = 1 * 1024 * 1024      # 1 MiB per destination

# Serializes in-process outbox mutations (append vs drain). The atomic rename is
# what guarantees consume-once; this lock keeps a crash-recovery read and the
# rename from racing another drain in the same process (the server process is the
# only drain consumer). Kept coarse — outbox volume is tiny.
_LOCK = threading.RLock()

# Anything outside alphanumerics, '_', '-', and '.' is replaced. The outbox
# filename is a single path component under logs/outbox/, so this plus the
# explicit '.' / '..' guard below blocks every traversal form.
_UNSAFE_RE = re.compile(r'[^A-Za-z0-9_.\-]')


def safe_filename(name: str) -> str:
    """Sanitize a destination name into a safe single-path-component filename.

    Path separators, ``:``, and other odd characters collapse to ``_``; a result
    that is exactly ``.`` or ``..`` (which survive the character filter but are
    traversal tokens as whole path components) is prefixed so it can never escape
    the outbox directory. ``../evil`` → ``.._evil``; ``..`` → ``_..``.
    """
    safe = _UNSAFE_RE.sub('_', str(name))
    if safe in ('', '.', '..'):
        safe = '_' + safe
    return safe


def resolve_outbox_dir(base_dir: Optional[os.PathLike] = None) -> Path:
    """Resolve the outbox root directory.

    Resolution mirrors how agent logs are located (see ``log.py``):
    an explicit ``base_dir`` (used by tests) wins; else the
    ``AGENT_CASCADE_OUTBOX_DIR`` override; else ``<AGENT_CASCADE_LOG_DIR>/outbox``;
    else ``<project root>/logs/outbox``. Never creates the directory.
    """
    if base_dir is not None:
        return Path(base_dir)
    env = os.getenv('AGENT_CASCADE_OUTBOX_DIR')
    if env:
        return Path(env)
    log_dir_env = os.getenv('AGENT_CASCADE_LOG_DIR')
    root = Path(log_dir_env) if log_dir_env else Path(__file__).resolve().parent.parent / 'logs'
    return root / 'outbox'


def _destination_path(destination: str, base_dir: Optional[os.PathLike] = None) -> Path:
    return resolve_outbox_dir(base_dir) / (safe_filename(destination) + '.jsonl')


def _safe_unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"[OUTBOX] Failed to remove {path}: {e}")


def _apply_caps(path: Path, ttl_s: float, max_bytes: int) -> None:
    """Best-effort staleness / size cap on a destination file (call under _LOCK).

    Drops the whole file if its newest write is older than the TTL (everything in
    it is stale), else trims it to the newest lines that fit under ``max_bytes``.
    """
    try:
        st = os.stat(path)
    except (FileNotFoundError, OSError):
        return
    if time.time() - st.st_mtime > ttl_s:
        _safe_unlink(path)
        return
    if st.st_size <= max_bytes:
        return
    # Trim to the newest lines that fit under the cap (drop oldest). Atomic
    # rewrite via temp + os.replace so a crash mid-trim never corrupts the file.
    try:
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
    except OSError as e:
        logger.warning(f"[OUTBOX] Failed to read {path} for trim: {e}")
        return
    kept: List[str] = []
    total = 0
    for ln in reversed(lines):
        b = len(ln.encode('utf-8'))
        if total + b > max_bytes:
            break
        kept.append(ln)
        total += b
    kept.reverse()
    tmp = path.with_name(path.name + '.tmp')
    try:
        # Binary write with explicit LF so the on-disk representation matches the
        # O_APPEND append path (text-mode 'w' would emit CRLF on Windows and skew
        # both the size accounting here and the JSONL format).
        with open(tmp, 'wb') as f:
            f.write(''.join(kept).encode('utf-8'))
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f"[OUTBOX] Failed to trim {path}: {e}")
        _safe_unlink(tmp)


def record_message(destination: str, sender: str, text: str,
                   *, base_dir: Optional[os.PathLike] = None,
                   ttl_s: float = DEFAULT_TTL_SECONDS,
                   max_bytes: int = MAX_FILE_BYTES) -> bool:
    """Persist one message destined for a (currently absent) agent.

    Appends a single JSONL line and applies the staleness / size cap first.
    Returns True on success, False on any failure (the caller then falls back to
    the legacy lossy error path so the message is never silently swallowed).
    """
    try:
        path = _destination_path(destination, base_dir)
        line = json.dumps(
            {'destination': destination, 'sender': sender, 'text': text, 'ts': time.time()},
            ensure_ascii=False,
        ) + '\n'
        with _LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            _apply_caps(path, ttl_s, max_bytes)
            # Single-line O_APPEND: atomic for a short append on a local fs,
            # and concurrent writers each land on their own line.
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            try:
                os.write(fd, line.encode('utf-8'))
            finally:
                os.close(fd)
        return True
    except Exception as e:  # never break the tool; caller degrades to lossy path
        logger.warning(f"[OUTBOX] Failed to durably record message to '{destination}': {e}", exc_info=True)
        return False


def _read_and_remove(path: Path) -> List[dict]:
    """Parse every JSONL record in *path* then delete it. No-op if absent."""
    records: List[dict] = []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
    except FileNotFoundError:
        return records
    except OSError as e:
        logger.warning(f"[OUTBOX] Failed to read {path}: {e}")
        return records
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            logger.warning(f"[OUTBOX] Skipping malformed outbox record in {path}")
            continue
        if isinstance(rec, dict):
            records.append(rec)
    _safe_unlink(path)
    return records


def drain_records(destination: str,
                  *, base_dir: Optional[os.PathLike] = None) -> List[dict]:
    """Atomically drain a destination's outbox file and return its records.

    Renames ``<name>.jsonl`` → ``<name>.jsonl.drained`` (consume-once: the rename
    removes the source, so a second / concurrent drain sees nothing). A leftover
    ``.drained`` from a crash between the rename and the delete is recovered
    (read + enqueued + removed) first, so a prior failure never blocks or drops
    that destination's messages.
    """
    try:
        path = _destination_path(destination, base_dir)
    except Exception as e:
        logger.warning(f"[OUTBOX] Bad destination '{destination}': {e}")
        return []
    drained_path = Path(str(path) + '.drained')
    records: List[dict] = []
    with _LOCK:
        # Recover a crashed drain's leftover before touching a fresh append.
        records.extend(_read_and_remove(drained_path))
        try:
            os.rename(path, drained_path)
        except FileNotFoundError:
            return records  # nothing new to drain
        except OSError as e:
            logger.warning(f"[OUTBOX] Failed to drain '{destination}': {e}")
            return records
        records.extend(_read_and_remove(drained_path))
    return records


def drain_into_pool(pool: 'AgentPool', destination: str,
                    *, base_dir: Optional[os.PathLike] = None) -> int:
    """Drain a destination's durable outbox into its live in-memory queue.

    Each drained record is re-tagged exactly like the live send path
    (``[MESSAGE from <sender>]: <text>``) and handed to
    ``pool.enqueue_message``. Returns the number of messages enqueued.
    """
    records = drain_records(destination, base_dir=base_dir)
    if not records:
        return 0
    enqueued = 0
    for rec in records:
        text = rec.get('text')
        if not isinstance(text, str) or not text:
            continue
        sender = rec.get('sender') or 'unknown'
        tagged_message = f"[MESSAGE from {sender}]: {text}"
        try:
            enqueue_steering_message(
                pool, destination, tagged_message,
                sender=sender, sender_kind=SENDER_KIND_AGENT)
            enqueued += 1
        except Exception as e:
            logger.warning(f"[OUTBOX] Failed to enqueue drained message for '{destination}': {e}")
    return enqueued
