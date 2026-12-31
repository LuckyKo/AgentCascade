"""Seam: "unfreeze the system prompt on a toolset change."

When the toolset changes — a deferred-tool ``tool_search`` unlock, or an MCP
enabled-set (server surface) change — it must be OK to **thaw** conversation[0]
for that turn so the normal per-turn refresh (the NOT-frozen branch of
``_refresh_system_prompt``) can re-derive it and pick up any OTHER stale content
(e.g. a work-folder change). The thaw is NOT a mandated rebuild: it only removes
the freeze barrier. ``_sync_turn_cache`` re-freezes at the end of the same turn,
so the thaw is bounded to exactly one rebuild.

The mechanism is a single narrow helper, ``AgentInstance.request_system_prompt_rebuild``
(sets ``_system_prompt_frozen = False`` and ``_last_config_version = -1`` under
``_compression_lock``), called from:
  - ``TurnSetupMixin._reconcile_mcp_resources_block`` (MCP server surface change),
    inside the content-changed branch — it does NOT call the builder directly, so the
    single NOT-frozen branch remains the only conv[0] writer.

Per-instance deferred-tool unlocks (``ToolSearch.call``) do NOT thaw ``conv[0]``:
the ``## AVAILABLE AGENTS`` block never depends on per-instance unlock state, so a
mid-run thaw only defers a spurious full system-prompt rebuild to the next ``run()``.

These tests pin the seam's contract and, critically, its SCOPE: a turn with no
toolset change must stay frozen + byte-identical (KV-safe). Harness reuse mirrors
``tests/test_system_prompt_freeze.py`` (``_make_*`` / ``_drive_setup_turn``) and
``tests/test_mcp_resources_targeted_refresh.py`` (the ``_isolate_mcp`` / fake
``MCPManager`` pattern — required so the real MCPManager singleton is never built).
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import agent_cascade.engine.helpers as helpers
import agent_cascade.tools.mcp_manager as mcp_manager_mod

from tests.test_system_prompt_freeze import (
    _make_engine,
    _make_instance,
    _make_pool,
    _drive_setup_turn,
)

# Distinctive server names — must not collide with agent-class names or 'worker1'.
SERVER_A = 'srv_alpha'
SERVER_B = 'srv_beta'

# Work-folder values rendered verbatim into the Session Metadata 'Working Dir' line.
# Used as the observable "other stale content" a full re-derive picks up but a frozen
# prompt cannot.
OLD_DIR = r'N:\work\OLD_DIR'
NEW_DIR = r'N:\work\NEW_DIR'


# ──────────────────────────────────────────────
# Shared helpers / fixtures
# ──────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _fake_mcp_manager(monkeypatch):
    """Replace MCPManager so the real singleton (daemon thread) is never constructed, and
    make ``is_mcp_tool`` recognize AC's ``server-tool`` naming (contains '-'). That is
    what makes a func_map entry a deferred-MCP candidate in ``tool_deferral.is_deferred_tool``;
    core names ('call_agent', 'tool_search') carry no '-' and stay core. Also disables
    lazy-connect so the unlock path's fire-and-forget pre-warm never touches the network.
    """
    class _NoToolMgr:
        @classmethod
        def is_mcp_tool(cls, tool_name):
            return '-' in tool_name

        def _server_tool_names(self, name):  # noqa: ARG002
            return set()

        def __init__(self, *a, **k):
            pass

        def ensure_connected_async(self, servers, pool):  # noqa: ARG002
            return None

        def server_for_tool(self, name):
            return name.split('-')[0]

    monkeypatch.setattr(mcp_manager_mod, 'MCPManager', _NoToolMgr)
    import agent_cascade.settings as _settings
    monkeypatch.setattr(_settings, 'MCP_LAZY_CONNECT', False, raising=False)


def _isolate_mcp(monkeypatch, tmp_path, mapping):
    """Point helpers._mcp_servers_path at a controlled tmp config. ``turn_setup`` shares
    the same ``_collect_enabled_mcp_lines`` function object as helpers, so this single patch
    drives both the reconcile fingerprint and ``_build_resources_block`` rendering identically.
    Mirrors ``tests/test_mcp_resources_targeted_refresh.py``."""
    cfg = tmp_path / 'mcp_servers.json'
    cfg.write_text(json.dumps(mapping), encoding='utf-8')
    monkeypatch.setattr(helpers, '_mcp_servers_path', lambda: cfg)
    return cfg


def _on_config():
    return {SERVER_A: {'command': 'x', 'args': [], 'description': 'alpha service'},
            SERVER_B: {'command': 'x', 'args': [], 'description': 'beta service'}}


def _a_off_config():
    return {SERVER_A: {'command': 'x', 'args': [], 'description': 'alpha service', 'enabled': False},
            SERVER_B: {'command': 'x', 'args': [], 'description': 'beta service'}}


def _with_work_folder(pool, base_dir):
    """Give the pool a live operation_manager so the Session Metadata 'Working Dir' line
    renders ``base_dir`` verbatim — the observable signal a full re-derive picks up.
    """
    pool.operation_manager = SimpleNamespace(
        base_dir=base_dir, extra_work_folders_ro=[], extra_work_folders_rw=[])


def _srv_func(name, desc):
    f = MagicMock()
    f.function = {'name': name, 'description': desc,
                  'parameters': {'type': 'object', 'properties': {}}}
    return f


def _add_deferred_mcp_tool(pool, name='srvalpha-do_thing'):
    """Add an MCP-prefixed deferred tool + tool_search to the template's function_map so
    ``tool_search`` has something to unlock and the MCP subsection is renderable."""
    tmpl = pool.get_template('coder')
    tmpl.function_map[name] = _srv_func(name, 'do the thing with gadgets')
    if 'tool_search' not in tmpl.function_map:
        tmpl.function_map['tool_search'] = _srv_func('tool_search', 'discover deferred tools')
    return name


def _drive_deferred_unlock(pool, inst, query='thing'):
    """Drive the REAL ``ToolSearch.call`` against a wired pool (agent_obj.pool.get_instance
    → inst). Returns the human text plus trailing JSON envelope."""
    from agent_cascade.tools.search_tools.tool_search import ToolSearch
    agent_obj = MagicMock()
    agent_obj.pool = pool
    pool.get_instance.return_value = inst
    ts = ToolSearch()
    return ts.call({'query': query}, agent_obj=agent_obj, agent_instance_name=inst.instance_name)


# ──────────────────────────────────────────────
# T1 — the generic seam: a thaw is bounded to exactly one rebuild, then re-freezes
# ──────────────────────────────────────────────


class TestThawAndRefreeze:

    def test_unfreeze_then_refreeze_after_turn(self, monkeypatch, tmp_path):
        """After a thaw, _system_prompt_frozen is False and _last_config_version is forced;
        a full turn re-derives and re-freezes, restoring _last_config_version == pool._config_version."""
        _isolate_mcp(monkeypatch, tmp_path, {})
        inst = _make_instance()
        pool = _make_pool(config_version=0)
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        assert inst._system_prompt_frozen is True
        assert OLD_DIR in inst.conversation[0].content

        inst.request_system_prompt_rebuild()
        assert inst._system_prompt_frozen is False          # barrier removed
        assert inst._last_config_version == -1              # forces a same-turn miss

        _drive_setup_turn(engine, inst)
        assert inst._system_prompt_frozen is True           # re-frozen at turn end
        assert inst._last_config_version == pool._config_version

    def test_idempotent_and_never_raises(self):
        """request_system_prompt_rebuild is safe to call repeatedly (frozen or thawed);
        it only ever leaves the two fields in the thawed state and never raises."""
        inst = _make_instance()
        for _ in range(3):
            inst.request_system_prompt_rebuild()
        assert inst._system_prompt_frozen is False
        assert inst._last_config_version == -1


# ──────────────────────────────────────────────
# T2 — a per-instance deferred-tool unlock does NOT thaw conv[0]
# ──────────────────────────────────────────────


class TestDeferredUnlockKeepsPromptFrozen:

    def test_unlock_keeps_prompt_frozen_and_cache_valid(self, monkeypatch, tmp_path):
        """A per-instance tool_search unlock never changes conv[0] (the AVAILABLE AGENTS
        block is derived from enabled MCP config and template core tools, not per-instance
        unlock state), so it must NOT thaw conv[0] or invalidate _last_config_version.
        Otherwise a thaw mid-run is inert for queued messages in the same run() and then
        forces a full system-prompt rebuild + KV-prefix prefill on the first post-run
        message."""
        _isolate_mcp(monkeypatch, tmp_path, {})
        inst = _make_instance()
        pool = _make_pool(config_version=0)
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)
        tool = _add_deferred_mcp_tool(pool)

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        before_content = inst.conversation[0].content
        assert inst._system_prompt_frozen is True
        assert inst._discovered_mcp_tools == []

        _drive_deferred_unlock(pool, inst, query='thing')
        assert tool in inst._discovered_mcp_tools           # unlock happened
        assert inst._system_prompt_frozen is True           # conv[0] stays frozen
        assert inst._last_config_version == pool._config_version

        _with_work_folder(pool, NEW_DIR)
        _drive_setup_turn(engine, inst)
        assert inst.conversation[0].content == before_content  # byte-identical, no rebuild
        assert inst._system_prompt_frozen is True

    def test_noop_research_does_not_unfreeze(self, monkeypatch, tmp_path):
        """A re-search that unlocks nothing new (toolset unchanged) must NOT clear the
        barrier — the freeze survives a pointless search."""
        _isolate_mcp(monkeypatch, tmp_path, {})
        inst = _make_instance()
        pool = _make_pool(config_version=0)
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)
        tool = _add_deferred_mcp_tool(pool)

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        assert inst._system_prompt_frozen is True

        _drive_deferred_unlock(pool, inst, query='thing')   # first unlock grows
        assert inst._discovered_mcp_tools == [tool]
        assert inst._system_prompt_frozen is True

        _drive_deferred_unlock(pool, inst, query='thing')   # no-growth re-search
        assert inst._discovered_mcp_tools == [tool]
        assert inst._system_prompt_frozen is True


# ──────────────────────────────────────────────
# T3 — NOT-frozen branch re-derives a work-folder change when thawed by a toolset change
# ──────────────────────────────────────────────


class TestRederiveOnThaw:

    def test_work_folder_change_picked_up_when_thawed(self, monkeypatch, tmp_path):
        """Control + treatment: a work-folder change is NOT visible to a FROZEN rebuild,
        but IS picked up once the seam thaws the prompt (proving the single NOT-frozen
        branch re-derives conv[0] from live sources)."""
        _isolate_mcp(monkeypatch, tmp_path, {})
        inst = _make_instance()
        pool = _make_pool(config_version=0)
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        assert inst._system_prompt_frozen is True
        assert OLD_DIR in inst.conversation[0].content

        # CONTROL: mutate the live work folder, force a rebuild the NORMAL (frozen) way.
        # A frozen rebuild does identity + first-injection only — the Working Dir must NOT update.
        _with_work_folder(pool, NEW_DIR)
        pool._config_version += 1
        _drive_setup_turn(engine, inst)
        assert NEW_DIR not in inst.conversation[0].content   # frozen rebuild cannot re-derive it
        assert OLD_DIR in inst.conversation[0].content

        # TREATMENT: the same work-folder value is present; now thaw via the seam.
        inst.request_system_prompt_rebuild()
        _drive_setup_turn(engine, inst)
        assert NEW_DIR in inst.conversation[0].content       # thawed rebuild re-derived it
        assert OLD_DIR not in inst.conversation[0].content
        assert inst._system_prompt_frozen is True            # re-frozen at turn end


# ──────────────────────────────────────────────
# T4 — an MCP-surface change unfreezes the prompt for that turn
# ──────────────────────────────────────────────


class TestMcpSurfaceChangeUnfreezes:

    def test_mcp_surface_change_unfreezes_and_refreezes(self, monkeypatch, tmp_path):
        """A frozen session whose MCP server surface changed gets a thaw (so the full
        NOT-frozen branch re-derives, picking up an unrelated work-folder change too),
        then re-freezes at turn end."""
        cfg = _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance()
        pool = _make_pool(config_version=0)
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)
        _add_deferred_mcp_tool(pool)  # tool_search gates the MCP subsection rendering

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        assert inst._system_prompt_frozen is True
        assert f'- **{SERVER_A}**: alpha service' in inst.conversation[0].content

        # An unrelated stale work-folder change (frozen rebuild could never pick it up)
        # plus the MCP surface change on the SAME boundary.
        _with_work_folder(pool, NEW_DIR)
        cfg.write_text(json.dumps(_a_off_config()), encoding='utf-8')  # toggle A off
        _drive_setup_turn(engine, inst)

        content = inst.conversation[0].content
        assert f'- **{SERVER_A}**:' not in content          # MCP change applied
        assert f'- **{SERVER_B}**: beta service' in content
        assert NEW_DIR in content                          # full re-derive picked up the work folder
        assert inst._system_prompt_frozen is True          # re-frozen at turn end


# ──────────────────────────────────────────────
# T5 — bespoke base survives the unfreeze → re-derive → re-freeze cycle
# ──────────────────────────────────────────────


class TestBespokeBaseSurvives:

    def test_bespoke_base_survives_thaw_cycle(self, monkeypatch, tmp_path):
        """A bespoke root keeps its caller-authored base (_bespoke_base_override) across
        the thaw → full re-derive → re-freeze cycle (never clobbered by the template soul)."""
        _isolate_mcp(monkeypatch, tmp_path, {})
        bespoke = 'You are worker1.\n\nBESPOKE HEADLINE — caller-authored base.'
        inst = _make_instance(content=bespoke)
        inst._bespoke_base_override = bespoke
        pool = _make_pool(config_version=0)
        # template.system_message differs from the bespoke base, so the assertion is
        # non-vacuous: a clobber would replace BESPOKE HEADLINE with the template soul.
        pool.get_template('coder').system_message = 'You are worker1.\n\nTEMPLATE SOUL.'
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        assert inst._system_prompt_frozen is True
        assert 'BESPOKE HEADLINE' in inst.conversation[0].content

        inst.request_system_prompt_rebuild()
        _drive_setup_turn(engine, inst)
        assert 'BESPOKE HEADLINE' in inst.conversation[0].content   # bespoke base survived
        assert inst._bespoke_base_override == bespoke               # field untouched
        assert inst._system_prompt_frozen is True                   # re-frozen at turn end


# ──────────────────────────────────────────────
# T6 — no-regression: a turn with NO toolset change stays frozen + byte-identical (KV-safe)
# ──────────────────────────────────────────────


class TestNoToolsetChangeStaysFrozen:

    def test_warm_turn_no_change_keeps_prompt_frozen_byte_stable(self, monkeypatch, tmp_path):
        """Two successive turns with no config change → conv[0] byte-identical, still
        frozen, and no rebuild happens. Pins that the seams do not accidentally thaw
        every turn (which would bust the KV prefix)."""
        _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance()
        pool = _make_pool(config_version=0)
        _with_work_folder(pool, OLD_DIR)
        engine = _make_engine(pool)
        _add_deferred_mcp_tool(pool)

        inst._last_config_version = -1
        _drive_setup_turn(engine, inst)
        after_turn1 = inst.conversation[0].content
        assert inst._system_prompt_frozen is True

        # Spy on the rebuild branch — it must NOT run on a warm, unchanged turn.
        calls = []
        orig = engine._refresh_system_prompt

        def spy(*a, **kw):
            calls.append(a)
            return orig(*a, **kw)
        engine._refresh_system_prompt = spy

        _drive_setup_turn(engine, inst)
        assert inst.conversation[0].content == after_turn1     # byte-identical
        assert inst._system_prompt_frozen is True              # still frozen
        assert calls == []                                     # warm cache hit, no rebuild
