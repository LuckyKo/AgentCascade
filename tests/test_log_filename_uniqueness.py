"""BUG_0453: log-filename uniqueness under same-second instantiation.

The on-disk log filename embeds a timestamp. If it were second-resolution only, two
loggers for the same ``(agent_class, instance_name)`` started in the same second (legacy
same-name roots) would resolve to the same path and clobber each other's session file.
The filename stamp is now derived from the module's monotonic timestamp counter, so it
carries microsecond resolution and cannot collide.
"""

import re
from pathlib import Path

from agent_cascade.logger.agent_instance_logger import (
    AgentInstanceLogger,
    _next_unique_filename_stamp,
)

# YYYYmmdd_HHMMSS + 6-digit microseconds (house format, cf. telemetry log names).
_STAMP_RE = re.compile(r'^\d{8}_\d{12}$')


def test_next_unique_filename_stamp_is_distinct():
    """Consecutive stamps never repeat and match the filename pattern."""
    stamps = [_next_unique_filename_stamp() for _ in range(200)]
    assert len(set(stamps)) == len(stamps)
    assert all(_STAMP_RE.match(s) for s in stamps)


def test_same_name_loggers_get_distinct_paths(tmp_path):
    """Two fresh loggers for the same (class, name) land on distinct files."""
    first = AgentInstanceLogger('coder', 'Maine', str(tmp_path))
    second = AgentInstanceLogger('coder', 'Maine', str(tmp_path))
    assert first.log_path != second.log_path
    assert Path(first.log_path).name.startswith('coder_Maine_')
