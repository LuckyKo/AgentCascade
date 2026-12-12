"""Unit tests for the system_info help="mcp" detail view (BUG_0540).

Covers the per-server MCP rendering that queries the MCPManager singleton:
  - per-server connection state (connected / parked / suppressed / disconnected)
  - per-server tool names and counts (stub union from _tool_server_map ∪ live
    cached schemas from _server_tools), shown with the '{server}-' register prefix
    stripped, in full (no truncation)
  - membership = config enable toggle only: a config-disabled server present in
    the runtime sets does not appear
  - hyphenated server names (e.g. chrome-devtools)
  - fail-soft degrade when the manager or its state is unreadable
  - the default (no-help) MCP section stays the static name+description block and
    does not leak the detail header.

The MCPManager singleton is built bare via object.__new__ (skips __init__ — no
event loop, no mcp import) with only the five state attrs the renderer reads, then
injected by monkeypatching MCPManager._instance so ``MCPManager()`` returns it. The
config path is monkeypatched too so config-known servers are deterministic.
"""

import json
import re
import threading
from types import SimpleNamespace

from agent_cascade.tools.custom import system_info as system_info_module
from agent_cascade.tools.custom.system_info import SystemInfo
from agent_cascade.tools.mcp_manager import MCPManager


def _state_for(out: str, server: str):
    """Return the ``state: <value>`` rendered under a given server block, or None."""
    m = re.search(rf'  {re.escape(server)}:\n    state: (\S+)', out)
    return m.group(1) if m else None


def _bare_manager(connected, parked, suppressed, tool_server_map, server_tools,
                  with_state=True):
    """A bare MCPManager carrying only the state attrs _render_mcp_detail reads.

    object.__new__ skips __init__ (no event-loop thread, no mcp import). ``clients``
    is set so that if MCPManager() still invokes __init__ on the singleton, its
    ``hasattr(self, 'clients')`` guard short-circuits and nothing else runs. With
    ``with_state=False`` only ``_mcp_lock`` is set, so the renderer's state read
    raises and the fail-soft path is exercised.
    """
    mgr = object.__new__(MCPManager)
    mgr.clients = {}
    mgr._mcp_lock = threading.Lock()
    if with_state:
        mgr._connected_servers = connected
        mgr._parked_servers = parked
        mgr._suppressed = suppressed
        mgr._tool_server_map = tool_server_map
        mgr._server_tools = server_tools
    return mgr


class TestSystemInfoMcpDetail:

    def _tool(self, monkeypatch, tmp_path, connected, parked, suppressed,
              tool_server_map, server_tools, config, with_state=True):
        mgr = _bare_manager(connected, parked, suppressed, tool_server_map,
                            server_tools, with_state=with_state)
        monkeypatch.setattr(MCPManager, '_instance', mgr)
        cfg = tmp_path / 'mcp_servers.json'
        cfg.write_text(json.dumps(config), encoding='utf-8')
        monkeypatch.setattr(system_info_module, '_mcp_servers_path', lambda: cfg)
        return SystemInfo(agent_pool=None)

    def _canonical(self, monkeypatch, tmp_path):
        """One connected (3 tools), one parked (1 stub), one suppressed (1 stub),
        one config-only 'delta' (disconnected, 0 tools), one disabled 'disabled'
        (excluded). Tool names use the real register-name form '{server}-{tool}'."""
        return self._tool(
            monkeypatch, tmp_path,
            connected={'alpha:hash1': 'cid1'},
            parked={'beta': {'command': 'node'}},
            suppressed={'gamma'},
            tool_server_map={
                'alpha-click': 'alpha', 'alpha-drag': 'alpha',
                'beta-ping': 'beta', 'gamma-scan': 'gamma',
            },
            server_tools={'alpha': [SimpleNamespace(name='alpha-fill')]},
            config={
                'alpha': {'command': 'a', 'enabled': True},
                'beta': {'command': 'b', 'enabled': True},
                'gamma': {'command': 'g', 'enabled': True},
                'delta': {'command': 'd', 'enabled': True},  # no live state -> disconnected
                'disabled': {'command': 'x', 'enabled': False},  # disabled -> excluded
            },
        )

    def test_renders_per_server_state_and_tools(self, monkeypatch, tmp_path):
        """Case 1: help='mcp' renders the detail header + per-server state and tools."""
        out = self._canonical(monkeypatch, tmp_path).call({'help': 'mcp'})
        assert '--- MCP Servers (detail) ---' in out
        for srv, expected in [('alpha', 'connected'), ('beta', 'parked'),
                              ('gamma', 'suppressed'), ('delta', 'disconnected')]:
            assert _state_for(out, srv) == expected
        # alpha's tool union = two stub registrations + one live cached schema,
        # each with the 'alpha-' register prefix stripped for display.
        assert 'click' in out and 'drag' in out and 'fill' in out

    def test_parked_server_shows_parked(self, monkeypatch, tmp_path):
        """Case 2: a lazy (parked) server reports 'parked', not 'connected'."""
        out = self._canonical(monkeypatch, tmp_path).call({'help': 'mcp'})
        assert _state_for(out, 'beta') == 'parked'

    def test_suppressed_server_shows_suppressed(self, monkeypatch, tmp_path):
        """Case 3: a suppressed (turned-off) server reports 'suppressed'."""
        out = self._canonical(monkeypatch, tmp_path).call({'help': 'mcp'})
        assert _state_for(out, 'gamma') == 'suppressed'

    def test_tool_counts_and_names_match(self, monkeypatch, tmp_path):
        """Case 4: tool counts/names match the seeded stub ∪ live union (prefix stripped)."""
        out = self._canonical(monkeypatch, tmp_path).call({'help': 'mcp'})
        assert 'tools (3)' in out          # alpha: click, drag, fill
        assert 'tools (1): ping' in out    # beta: stub only
        assert 'tools (1): scan' in out    # gamma: stub only
        # config-only server with no MCPManager record shows the 0-tool branch
        assert 'delta:\n    state: disconnected\n    tools (0): (none)' in out

    def test_register_prefix_stripped(self, monkeypatch, tmp_path):
        """Displayed tool names must NOT carry the '{server}-' register prefix."""
        out = self._canonical(monkeypatch, tmp_path).call({'help': 'mcp'})
        for raw in ('alpha-click', 'alpha-drag', 'alpha-fill', 'beta-ping', 'gamma-scan'):
            assert raw not in out

    def test_hyphenated_server_name_state_and_split(self, monkeypatch, tmp_path):
        """A hyphenated server name (e.g. chrome-devtools) resolves connected correctly
        (split is on ':'), and its prefixed register names strip to bare names."""
        tool = self._tool(
            monkeypatch, tmp_path,
            connected={'chrome-devtools:hash1': 'c1'},
            parked={}, suppressed={},
            tool_server_map={'chrome-devtools-click': 'chrome-devtools',
                             'chrome-devtools-drag': 'chrome-devtools'},
            server_tools={},
            config={'chrome-devtools': {'command': 'x', 'enabled': True}},
        )
        out = tool.call({'help': 'mcp'})
        assert _state_for(out, 'chrome-devtools') == 'connected'
        assert 'tools (2): click, drag' in out

    def test_disabled_config_server_excluded(self, monkeypatch, tmp_path):
        """A config server flagged enabled:False does not appear in the detail view."""
        out = self._canonical(monkeypatch, tmp_path).call({'help': 'mcp'})
        assert _state_for(out, 'disabled') is None

    def test_config_disabled_server_in_runtime_sets_excluded(self, monkeypatch, tmp_path):
        """Membership is the config toggle only: a server with enabled:False that
        still appears in the runtime state sets (parked AND suppressed) is dropped
        from the detail view."""
        tool = self._tool(
            monkeypatch, tmp_path,
            connected={'liveoff:h': 'c'},
            parked={'parkedoff': {'command': 'p'}, 'parkedon': {'command': 'q'}},
            suppressed={'supoff'},
            tool_server_map={'liveoff-x': 'liveoff', 'parkedoff-y': 'parkedoff',
                             'supoff-z': 'supoff'},
            server_tools={},
            config={
                'parkedon': {'command': 'a', 'enabled': True},
                'liveoff': {'command': 'b', 'enabled': False},
                'parkedoff': {'command': 'c', 'enabled': False},
                'supoff': {'command': 'd', 'enabled': False},
            },
        )
        out = tool.call({'help': 'mcp'})
        assert _state_for(out, 'parkedon') == 'parked'
        for dropped in ('liveoff', 'parkedoff', 'supoff'):
            assert _state_for(out, dropped) is None
            assert f'  {dropped}:' not in out

    def test_no_help_output_unchanged(self, monkeypatch, tmp_path):
        """Case 5: regression — the default (no-help) MCP section is the static
        name+description block and does not leak the detail header."""
        out = self._canonical(monkeypatch, tmp_path).call('')
        assert '--- MCP Servers ---' in out      # static block still present
        assert 'alpha' in out                    # config server names still listed
        assert '--- MCP Servers (detail) ---' not in out  # detail not leaked into default view
        # the mcp topic is advertised on the default 'Help Topics:' line (discoverability)
        topics_line = next(ln for ln in out.splitlines() if 'Help Topics:' in ln)
        assert 'mcp' in topics_line

    def test_long_tool_list_full_no_truncation(self, monkeypatch, tmp_path):
        """Case 6: a server with many tools shows the COMPLETE tool list — full
        count, every name, no ellipsis (BUG_0553)."""
        names = [f'big-tool{i:02d}' for i in range(1, 13)]  # 12 tools -> all shown
        tool = self._tool(
            monkeypatch, tmp_path,
            connected={'big:h': 'c'},
            parked={}, suppressed={},
            tool_server_map={n: 'big' for n in names},
            server_tools={},
            config={'big': {'command': 'b', 'enabled': True}},
        )
        out = tool.call({'help': 'mcp'})
        assert 'tools (12):' in out
        assert '…' not in out
        for i in range(1, 13):
            assert f'tool{i:02d}' in out  # 'big-' register prefix stripped

    def test_fail_soft_state_unavailable(self, monkeypatch, tmp_path):
        """The renderer never raises: a manager whose state attrs are missing degrades
        to a clear message."""
        tool = self._tool(monkeypatch, tmp_path,
                          connected={}, parked={}, suppressed={},
                          tool_server_map={}, server_tools={},
                          config={}, with_state=False)
        out = tool.call({'help': 'mcp'})
        assert '--- MCP Servers (detail) ---' in out
        assert '(MCP state unavailable)' in out

    def test_fail_soft_manager_unavailable(self, monkeypatch, tmp_path):
        """The renderer never raises: if constructing the MCPManager fails it degrades
        to a clear message."""
        def _boom(cls, *args, **kwargs):
            raise RuntimeError('MCPManager unavailable')
        monkeypatch.setattr(MCPManager, '__new__', staticmethod(_boom))
        out = SystemInfo(agent_pool=None).call({'help': 'mcp'})
        assert '--- MCP Servers (detail) ---' in out
        assert '(MCP manager unavailable)' in out
