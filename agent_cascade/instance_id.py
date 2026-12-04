"""
Instance ID module — validation, retrieval, and path helpers for parallel AC instances.

Allows multiple Agent Cascade instances to run in parallel with isolated logs,
settings, and telemetry data. Empty instance ID = legacy single-instance behavior.
"""

import os
import re
from pathlib import Path

_INSTANCE_ID_PATTERN = re.compile(r'^[a-zA-Z0-9_]+$')
_MAX_INSTANCE_ID_LENGTH = 64


def validate_instance_id(instance_id: str) -> str:
    """Validate and normalize an instance ID string.

    Args:
        instance_id: Raw instance ID from env var or CLI

    Returns:
        Validated, stripped instance ID (empty string if input was empty)

    Raises:
        ValueError: If instance ID contains invalid characters or exceeds max length
    """
    if instance_id is None or not str(instance_id).strip():  # Covers None, empty, whitespace-only
        return ''

    normalized = str(instance_id).strip()

    if not _INSTANCE_ID_PATTERN.match(normalized):
        raise ValueError(
            'Invalid instance ID: must contain only alphanumeric characters and underscores (a-z, A-Z, 0-9, _)')

    if len(normalized) > _MAX_INSTANCE_ID_LENGTH:
        raise ValueError(f"Instance ID exceeds maximum length of {_MAX_INSTANCE_ID_LENGTH} characters")

    return normalized


def get_instance_id() -> str:
    """Return the current AC instance ID, or empty string for legacy single-instance mode.

    Reads from AGENT_CASCADE_INSTANCE_ID environment variable.
    The value is validated at startup; this function assumes it's already valid.
    """
    return os.getenv('AGENT_CASCADE_INSTANCE_ID', '')


def get_instance_suffix() -> str:
    """Return '_<instance_id>' suffix for file paths, or empty string if no instance ID."""
    iid = get_instance_id()
    return f"_{iid}" if iid else ''


def instance_scoped_filename(stem: str, ext: str = '.json') -> str:
    """Return the instance-scoped file name for a config file.

    ``pool_settings`` -> ``pool_settings.json`` in single-instance mode, or
    ``pool_settings_<instance_id>.json`` when ``AGENT_CASCADE_INSTANCE_ID`` is set. The same
    rule applies to every per-instance config file (e.g. ``api_endpoints``), so parallel
    instances - and, in particular, pytest processes (which set a ``test_<pid>`` instance ID) -
    can never open the single-instance file that the live server uses.

    Args:
        stem: File name without extension.
        ext: Extension including the leading dot (default '.json').
    """
    return f"{stem}{get_instance_suffix()}{ext}"


def make_instance_dir(base_path: str) -> str:
    """Create an instance-specific directory path.

    If instance ID is set, appends it as suffix to the base directory name.
    Example: 'workspace/telemetry' + instance_id='prod' → 'workspace/telemetry_prod'

    Args:
        base_path: Base directory path (e.g., 'workspace/logs')

    Returns:
        Instance-specific directory path or original if no instance ID
    """
    suffix = get_instance_suffix()
    if not suffix:
        return base_path

    p = Path(base_path)
    result = str(p.parent / f"{p.name}{suffix}")
    return result.replace('\\', '/')


def get_session_log_dir(agent_pool):
    """Return the instance-aware session log directory for the given pool.

    Resolves <base>/logs where base is operation_manager.base_dir (if available)
    or DEFAULT_WORKSPACE, then routes through make_instance_dir() so named
    instances read from logs_<id>. Returns a Path.

    Args:
        agent_pool: The AgentPool instance (may be None or lack operation_manager).

    Returns:
        Path to the resolved session log directory.
    """
    from agent_cascade.settings import DEFAULT_WORKSPACE
    if agent_pool and getattr(agent_pool, 'operation_manager', None):
        base = agent_pool.operation_manager.base_dir / 'logs'
    else:
        base = Path(DEFAULT_WORKSPACE) / 'logs'
    return Path(make_instance_dir(str(base)))


def get_session_files_dir(agent_pool) -> Path:
    """Return the instance-aware session-file (manifest) directory for the given pool.

    ``<session-log-dir>/sessions`` — a subdir of :func:`get_session_log_dir`, so it inherits the
    ``make_instance_dir`` per-instance isolation for free and every read path that wants to honor
    isolation routes through here (never hardcode ``.../'logs'/'sessions'``). Being a subdir keeps
    session files invisible to the non-recursive top-level ``*.jsonl`` scans (boot-scan, FTS,
    retention), and ``.session.json`` is never matched by the retention ``*.jsonl`` globs, so a
    manifest cannot be aged away.
    """
    from agent_cascade.session_file import session_files_dir_for_log_dir
    return session_files_dir_for_log_dir(get_session_log_dir(agent_pool))
