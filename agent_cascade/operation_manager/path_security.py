"""Path resolution and security — cached containment check, thread-local helpers, and mixin."""

import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

# Thread-local storage for current instance name during tool execution.
# Set by execution_engine before each tool call so _resolve_path can queue warnings.
_thread_locals = threading.local()


# ─── Path-resolution exceptions ──────────────────────────────────────────────


class AmbiguousPathError(ValueError):
    """Raised when a MUTATING operation resolves an ambiguous relative path.

    A relative path is ambiguous when it resolves under ``base_dir`` AND a
    same-named entry also exists under an extra work folder. The resolver would
    otherwise return the base-dir guess, which the caller may not own; a bulk
    delete then escalates that single non-owned guess into one aggregate approval
    that can block forever (BUG_0610).

    Mutating tools (``delete_file``/``write_file``/``edit_file``) opt in via
    ``_resolve_path(..., ambiguous_fail_fast=True)`` so they abort fast with an
    actionable error instead. Read tools keep the advisory warn-and-proceed
    contract (BUG_0087). ``candidates`` holds the two roots in order
    ``[base_guess, shadow]``.
    """

    def __init__(self, message: str, candidates: Optional[List['Path']] = None) -> None:
        super().__init__(message)
        self.candidates: List['Path'] = list(candidates) if candidates else []

# ─── Module-level cached helpers ──────────────────────────────────────────


@lru_cache(maxsize=512)
def _path_is_contained_cached(path_str: str, container_str: str) -> bool:
    """Cached path containment check using os.path.commonpath().

    Prevents sibling-directory escape. Case-insensitive on all platforms.
    Cached to avoid repeated commonpath() calls during file operations.
    """
    try:
        common = os.path.commonpath([path_str, container_str])
        return common.lower() == container_str.lower()
    except ValueError:
        # Different drive letters on Windows (e.g., C:\ vs D:\)
        return False


# ─── Path normalization helpers ─────────────────────────────────────────────


def _normalize_separators(path: str) -> str:
    """Normalize backslash path separators to forward slashes.

    pathlib accepts '/' on every platform (``WindowsPath('a/b') == WindowsPath('a\\b')``), so this
    makes downstream resolution platform-independent. Pure string transform — no filesystem access,
    safe to unit-test in isolation on any OS.

    No-op for inputs that contain no backslashes (forward-slash / relative / absolute). It does NOT
    weaken containment: it runs before resolution and the ``commonpath``-based containment check is
    applied to the fully-resolved path regardless of separator form (UNC and ``..`` escapes stay blocked).
    """
    return path.replace('\\', '/')


# ─── Thread-local instance name helpers ───────────────────────────────────


def _queue_tool_warning(pool, instance_name: Optional[str], warning_text: str) -> bool:
    """Queue a tool warning for the given agent instance.

    Appends *warning_text* to the instance's _tool_warnings list so it can be
    drained into the next tool response by execution_engine. Thread-safe via
    the instance's _compression_lock (reentrant RLock). Dedup guard prevents
    identical warnings from being queued multiple times in one drain cycle.

    BUG_0416: now returns whether the warning actually landed, so callers can
    distinguish a real queue-land from a silent no-op (inst gone / dedup hit)
    for telemetry.

    Args:
        pool: AgentPool for looking up instances (or None — best-effort).
        instance_name: Agent instance name (None → no-op).
        warning_text: Warning string to queue.
    Returns:
        True if the warning was appended, False on any no-op path (bad args,
        instance gone, dedup hit, or exception).
    """
    if not instance_name or not pool:
        return False

    try:
        inst = pool.get_instance(instance_name)
        if inst is not None:
            with inst._compression_lock:
                # Dedup guard — skip if exact same warning already queued (field is typed List[str])
                if warning_text in inst._tool_warnings:
                    return False
                inst._tool_warnings.append(warning_text)
                return True
    except Exception:
        # Non-critical — warnings are best-effort hints for the agent
        from agent_cascade.log import logger
        logger.debug(f"Failed to queue tool warning for '{instance_name}'")
    return False


def _get_current_instance_name() -> Optional[str]:
    """Get the current agent instance name from thread-local storage.

    Set by execution_engine before each tool call via set_current_instance_name().
    Returns None if not set (e.g., called outside tool execution context).
    """
    return getattr(_thread_locals, 'instance_name', None)


def clear_current_instance_name() -> None:
    """Clear the current instance name from thread-local storage.

    Called after draining warnings to prevent stale references in subsequent calls.
    """
    _thread_locals.instance_name = None


def set_current_instance_name(name: str) -> None:
    """Set the current agent instance name in thread-local storage.

    Called by execution_engine before each tool call so that _resolve_path
    can queue warnings to the correct instance.
    """
    _thread_locals.instance_name = name


# ─── Mixin: Path resolution methods for OperationManager ──────────────────


class PathSecurityMixin:
    """Path resolution and security methods. Expects self to have __init__-set attributes."""

    @staticmethod
    def _path_is_contained(path: Path, container: Path) -> bool:
        """Check if *path* is inside *container* using the cached containment check."""
        return _path_is_contained_cached(str(path), str(container))

    @staticmethod
    def _parse_extra_prefix(path: str, suffix: str, prefix_label: str, folders: list) -> tuple:
        """Parse and validate an extra prefix path (e.g., /extra_rw_0/foo or /extra_ro_1/bar).

        Args:
            path: Original path string, used in error messages.
            suffix: Portion after the prefix (e.g., "0/foo").
            prefix_label: Human-readable label for error messages (e.g., "/extra_rw_").
            folders: List of folders to index into.

        Returns:
            Tuple of (folder_path, remaining_subpath) where remaining_subpath is
            always relative (leading separators stripped) and is empty for a bare
            mount root (e.g. "/extra_rw_0"), so callers join it onto the folder.

        Raises:
            ValueError: If the path is malformed or index is out of range.
        """
        if not suffix:
            raise ValueError(f"Path '{path}' is incomplete: '{prefix_label}' requires an index and subpath")

        # Find first separator after the index component
        sep_pos = suffix.find('/')
        alt_sep_pos = suffix.find('\\')
        if sep_pos == -1:
            sep_pos = alt_sep_pos
        elif alt_sep_pos != -1 and alt_sep_pos < sep_pos:
            sep_pos = alt_sep_pos

        if sep_pos == -1:
            # Bare mount root with no subpath (e.g. suffix "0" from "/extra_rw_0"): the
            # whole suffix is the index. Resolve to the mount folder itself so list_dir /
            # grep can enumerate it — only the subpath is optional, the index must still be
            # a valid integer in range (validated below).
            first_comp = suffix
            remaining = ''
        else:
            first_comp = suffix[:sep_pos]
            remaining = suffix[sep_pos + 1:]

        try:
            idx = int(first_comp)
        except ValueError:
            raise ValueError(f"Path '{path}' contains an invalid index for {prefix_label} prefix")

        if idx < 0 or idx >= len(folders):
            raise ValueError(f"Path '{path}' uses {prefix_label.strip('/_')} index {idx}, but only "
                             f"{len(folders)} extra {'RW' if 'rw' in prefix_label else 'RO'} folder(s) are configured")

        # Strip leading separators from remaining to prevent absolute path escape
        while remaining and remaining[0] in ('/', '\\'):
            remaining = remaining[1:]

        return folders[idx], remaining

    def _resolve_path(self, path: str, mode: str = 'ro', instance_name: Optional[str] = None,
                      ambiguous_fail_fast: bool = False) -> Path:
        """Resolve a path to be within the allowed directories (security).

        Args:
            path: The path string to resolve.
            mode: Access mode — "ro" for read-only, "rw" for read-write.
            instance_name: Agent instance name for queuing warnings when paths
                resolve from extra work folders instead of base_dir. If None,
                falls back to the thread-local current instance name.
            ambiguous_fail_fast: When True (mutating tools only, BUG_0610), an
                ambiguous relative path (base-dir guess + same-named shadow under
                an extra folder) raises :class:`AmbiguousPathError` instead of
                returning the base guess with an advisory warning. Default False
                keeps the BUG_0087 warn-and-proceed contract for every existing
                and read-only caller.

        Returns:
            Resolved Path object within allowed directories.

        Raises:
            AmbiguousPathError: only when ``ambiguous_fail_fast`` is True and the
                path is ambiguous (see above).
        """
        # Resolve instance name: explicit param > thread-local > None
        if instance_name is None:
            instance_name = _get_current_instance_name()

        # Normalize backslash separators to forward slashes so the virtual-prefix guards and the
        # absolute check below behave identically on Windows and POSIX. No-op for inputs without
        # backslashes; does not weaken containment (see _normalize_separators).
        path = _normalize_separators(path)

        # Track whether the original input was a direct absolute path.
        # Only direct absolute paths (e.g., N:\work\WD\AgentCascade\file.py) are silent.
        # Virtual prefixes (/workspace/, /extra_rw_N, /extra_ro_N) and relative paths
        # that resolve outside base_dir get a warning, even if they start with "/".
        # Must use precise prefix checks to avoid false positives like "/workspace_extra".
        is_virtual_prefix = (path == '/workspace' or path.startswith('/workspace/') or path.startswith('/extra_rw_') or
                             path.startswith('/extra_ro_'))
        direct_absolute = Path(path).is_absolute() and not is_virtual_prefix

        # Handle virtual /workspace/ prefix and Docker extra path prefixes (/extra_rw_N, /extra_ro_N)
        clean_path = path
        extra_prefix_resolved = None

        if clean_path.startswith('/workspace/'):
            clean_path = clean_path[len('/workspace/'):]
        elif clean_path.startswith('workspace/'):
            clean_path = clean_path[len('workspace/'):]
        elif clean_path == '/workspace' or clean_path == 'workspace':
            clean_path = '.'
        elif clean_path.startswith('/extra_rw_'):
            # Map /extra_rw_N → extra_work_folders_rw[N]
            suffix = clean_path[len('/extra_rw_'):]
            extra_folder, clean_path = self._parse_extra_prefix(path, suffix, '/extra_rw_', self.extra_work_folders_rw)
            extra_prefix_resolved = extra_folder
        elif clean_path.startswith('/extra_ro_'):
            # Map /extra_ro_N → extra_work_folders_ro[N]
            if mode != 'ro':
                raise ValueError(f"Path '{path}' refers to a read-only extra folder but was requested with mode='rw'. "
                                 f"Use mode='ro' for paths under /extra_ro_*")
            suffix = clean_path[len('/extra_ro_'):]
            extra_folder, clean_path = self._parse_extra_prefix(path, suffix, '/extra_ro_', self.extra_work_folders_ro)
            extra_prefix_resolved = extra_folder

        # If the path is already absolute (e.g., an agent passing
        # "N:\work\WD\AgentCascade" to access an extra work folder), use it directly
        # instead of joining with base_dir — on Windows, Path(base) / abs_path
        # replaces base entirely, which can cause security check mismatches.
        if Path(clean_path).is_absolute():
            resolved = Path(clean_path).resolve()
        elif extra_prefix_resolved is not None:
            # Path came from /extra_rw_N or /extra_ro_N prefix — join with the mapped folder
            resolved = (extra_prefix_resolved / clean_path).resolve()
        else:
            # Try base_dir first
            resolved = (self.base_dir / clean_path).resolve()

            # Only fall back to an extra work folder when the full path is absent AND base_dir
            # cannot host it. For a WRITE (mode='rw'), base_dir is a valid target whenever its
            # parent dir exists, so we must NOT fall back there (BUG_0108). For READS (mode='ro')
            # keep the original behaviour: an existing file under an extra repo must still be
            # found even when base_dir happens to hold a same-named parent dir.
            if not resolved.exists() and not (mode == 'rw' and resolved.parent.exists()):
                # BUG_0031: For new-file writes, the full path doesn't exist anywhere yet,
                # so the exists() check below always fails. Instead, check whether the
                # PARENT DIRECTORY exists in an extra folder — if it does, prefer that
                # over base_dir (the agent's active context is likely that extra repo).
                for extra in self.extra_work_folders_rw:
                    candidate_parent = (extra / clean_path).parent
                    if candidate_parent.exists():
                        resolved = (extra / clean_path).resolve()
                        break
                else:
                    # Fall back to the original behavior: check if the full path exists
                    for extra in self.extra_work_folders_rw:
                        candidate = (extra / clean_path).resolve()
                        if candidate.exists():
                            resolved = candidate
                            break
                    else:
                        for extra in self.extra_work_folders_ro:
                            candidate = (extra / clean_path).resolve()
                            if candidate.exists():
                                resolved = candidate
                                break

        # 1. Base directory is always RW (and thus RO) — no warning needed
        if self._path_is_contained(resolved, self.base_dir):
            # BUG_0087: a relative path that EXISTS under base_dir never reaches the extra-folder
            # fallback above, so a same-named directory under an extra work path (e.g. a bare
            # `agent_cascade/` holding only .agent_lessons under the workspace root) shadows the real
            # project and the caller gets a false "no matches". Which root wins is deliberately
            # unchanged — this is advisory only, so existing behaviour/tests stay intact.
            if not direct_absolute and extra_prefix_resolved is None and clean_path not in ('', '.'):
                for extra in self.extra_work_folders_rw + self.extra_work_folders_ro:
                    shadow = extra / clean_path
                    if shadow.exists():
                        if ambiguous_fail_fast:
                            # Mutating caller (BUG_0610): fail fast instead of returning a
                            # base-dir guess the caller may not own — that guess escalates a
                            # bulk delete into one aggregate approval that can stall forever.
                            raise AmbiguousPathError(
                                f"'{path}' is ambiguous: candidate under base {resolved}; same "
                                f"name also exists under {shadow}. Use an absolute path.",
                                candidates=[resolved, shadow],
                            )
                        _queue_tool_warning(self.agent_pool, instance_name,
                                            f"relative path '{path}' resolved to {resolved}; an entry with "
                                            f"the same name also exists under {shadow}. Use an absolute path to disambiguate.")
                        break
            return resolved

        # 2. Check extra RW folders (allowed for both RO and RW)
        for extra in self.extra_work_folders_rw:
            if self._path_is_contained(resolved, extra):
                if not direct_absolute:
                    _queue_tool_warning(self.agent_pool, instance_name,
                                        f"Path '{path}' resolved to extra RW folder: {resolved}")
                return resolved

        # 3. Check extra RO folders (allowed only if mode is "ro")
        if mode == 'ro':
            for extra in self.extra_work_folders_ro:
                if self._path_is_contained(resolved, extra):
                    if not direct_absolute:
                        _queue_tool_warning(self.agent_pool, instance_name,
                                            f"Path '{path}' resolved to extra RO folder: {resolved}")
                    return resolved

        raise ValueError(f"Path '{path}' is outside the allowed {mode.upper()} directories")
