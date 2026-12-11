"""BUG_0535 — ``is_valid_mcp_servers`` accepts an optional string ``description``.

The MCP resources-block feature (engine/helpers.py::_collect_enabled_mcp_lines)
reads a human-authored ``description`` per server. The validator is whitelist-free
(unknown keys already pass), but the explicit optional check makes the contract
clear and future-proof against a stricter whitelist. Backward-compatible: configs
without ``description`` still validate.

No real MCP connection: ``MCPManager`` is built via ``object.__new__`` (bypasses the
singleton ``__new__``/``__init__`` that starts a daemon event-loop thread) — only the
pure ``is_valid_mcp_servers`` method is exercised.

Run serially (pytest.ini pins xdist):
    python -m pytest tests/test_mcp_server_description.py -q -n 0
"""

import sys
import threading
from pathlib import Path

# Ensure top-level imports work (mirror tests/test_mcp_enabled_filter.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.tools.mcp_manager import MCPManager  # noqa: E402


def _make_mgr() -> MCPManager:
    """A fresh MCPManager that bypasses the singleton __new__/__init__.

    __init__ would start a daemon event-loop thread and monkey-patch mcp — irrelevant
    here; is_valid_mcp_servers reads only the config dict passed to it.
    """
    mgr = object.__new__(MCPManager)
    mgr._mcp_lock = threading.Lock()
    return mgr


class TestIsValidMcpServersDescription:
    def test_description_present_is_valid(self):
        mgr = _make_mgr()
        cfg = {'mcpServers': {'srv': {'command': 'x', 'args': [], 'description': 'does stuff'}}}
        assert mgr.is_valid_mcp_servers(cfg)

    def test_description_absent_is_valid(self):
        """Backward-compatible: existing configs with no description still validate."""
        mgr = _make_mgr()
        cfg = {'mcpServers': {'srv': {'command': 'x', 'args': []}}}
        assert mgr.is_valid_mcp_servers(cfg)

    def test_description_non_string_is_rejected(self):
        mgr = _make_mgr()
        cfg = {'mcpServers': {'srv': {'command': 'x', 'args': [], 'description': 123}}}
        assert not mgr.is_valid_mcp_servers(cfg)
