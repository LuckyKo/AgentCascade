"""BUG_0535 follow-up: targeted, freeze-bypassing refresh of the
``## AVAILABLE AGENTS`` block (its ``### Available MCP Servers`` subsection) when the
MCP enabled-set/tool-set changes, while keeping the block byte-identical
(KV-cache-stable) when MCP is unchanged.

The signal is a per-instance fingerprint of ``_collect_enabled_mcp_lines()``
(``instance._last_seen_mcp_fp``), reconciled above the working-set cache gate in
``_setup_turn``. See ``TurnSetupMixin._reconcile_mcp_resources_block``.

Harness reuse (do NOT rebuild fixtures):
  - tests/test_system_prompt_freeze.py: ``_make_instance`` / ``_make_pool`` /
    ``_make_engine`` / ``_drive_setup_turn`` and the ``_last_config_version = -1``
    "force rebuild" idiom.
  - tests/test_nested_agent_calls.py: the ``_fake_mcp_manager`` pattern (a class with an
    ``is_mcp_tool`` classmethod + ``_server_tool_names``) — required because
    ``helpers._get_active_functions_from_template`` (helpers.py:122) lazy-imports and
    calls ``MCPManager.is_mcp_tool`` inside ``_build_resources_block`` (bug0535 memory
    gotcha 1) — and patching ``helpers._mcp_servers_path`` so the real MCPManager
    singleton (which spawns a daemon thread) is never constructed.

Discriminator note: after ANY turn ``_last_config_version == pool._config_version`` is
restored by ``_sync_turn_cache``, so that field is NOT the rebuild signal. The robust
signal is whether ``_refresh_system_prompt`` is CALLED during the turn — skipped on a
warm cache-hit, called only after a forced working-set bust. We spy on it.
"""

import json
from unittest.mock import MagicMock

import pytest

import agent_cascade.engine.helpers as helpers
import agent_cascade.engine.turn_setup as turn_setup

from tests.test_system_prompt_freeze import (
    _make_engine,
    _make_instance,
    _make_pool,
    _drive_setup_turn,
)

# Distinctive server names — must not collide with agent-class names or 'worker1'.
SERVER_A = 'srv_alpha'
SERVER_B = 'srv_beta'

# Prompt WITHOUT a '## AVAILABLE AGENTS' block: the engine's first-injection builds it
# (including the MCP subsection) from config on turn 1. The reconcile only re-writes an
# EXISTING block, so on turn 1 it early-returns (block absent) + stamps the marker.
NO_BLOCK_CONTENT = (
    'You are worker1.\n\n'
    '## Active Skills\n\n'
    '### Skill self-augmentation\n'
    'Self-Augmentation Protocol body here.'
)


def _srv(desc=None, enabled=True):
    """A minimal MCP server spec (all our servers carry a description so the tool-name
    fallback — and therefore ``_server_tool_names`` — is never exercised)."""
    spec = {'command': 'x', 'args': []}
    if desc is not None:
        spec['description'] = desc
    if not enabled:
        spec['enabled'] = False
    return spec


@pytest.fixture(autouse=True)
def _fake_mcp_manager(monkeypatch):
    """Replace the MCPManager class so the real singleton (daemon thread) is never
    constructed. ``is_mcp_tool`` is required because
    ``helpers._get_active_functions_from_template`` calls it (lazy import) inside
    ``_build_resources_block``. Mirrors ``tests/test_nested_agent_calls.py``."""
    class _NoToolMgr:
        @classmethod
        def is_mcp_tool(cls, tool_name):  # noqa: ARG003
            return False

        def _server_tool_names(self, name):  # noqa: ARG002
            return set()

    monkeypatch.setattr('agent_cascade.tools.mcp_manager.MCPManager', _NoToolMgr)


def _write_cfg(tmp_path, mapping):
    cfg = tmp_path / 'mcp_servers.json'
    cfg.write_text(json.dumps(mapping), encoding='utf-8')
    return cfg


def _isolate_mcp(monkeypatch, tmp_path, mapping):
    """Point helpers._mcp_servers_path at a controlled tmp config and return its path.

    ``turn_setup._collect_enabled_mcp_lines`` is the SAME function object as helpers',
    and it reads helpers._mcp_servers_path() at CALL time, so this single patch drives
    both the reconcile fingerprint and _build_resources_block rendering identically.
    """
    cfg = _write_cfg(tmp_path, mapping)
    monkeypatch.setattr(helpers, '_mcp_servers_path', lambda: cfg)
    return cfg


def _fingerprint():
    """Compute the expected marker from the live (patched) config."""
    return turn_setup._mcp_lines_fingerprint(helpers._collect_enabled_mcp_lines())


def _freeze(inst, pool, engine):
    """Drive turn 1 to build+inject the block, then freeze (turn 1 forces a rebuild).

    Adds tool_search to the agent template first: the '### Available MCP Servers'
    subsection in the resources block is gated on tool_search (the agent must be able to
    discover the deferred tools it lists), so a test that asserts the MCP block is present
    must model an agent that can use it. (helpers._build_resources_block gate.)"""
    tmpl = pool.get_template(inst.agent_class)
    if 'tool_search' not in tmpl.function_map:
        _ts = MagicMock()
        _ts.function = {'name': 'tool_search', 'description': 'tool_search tool', 'parameters': {}}
        tmpl.function_map['tool_search'] = _ts
    inst._last_config_version = -1
    _drive_setup_turn(engine, inst)


def _spy_refresh(engine):
    """Return a list that records every _refresh_system_prompt call made after install.

    A warm cache-hit returns before the rebuild branch, so _refresh_system_prompt is NOT
    called; only a forced working-set bust invokes it. Thus 'list stays empty' ==
    'no rebuild', and 'len >= 1' == 'a rebuild happened'.
    """
    calls = []
    orig = engine._refresh_system_prompt

    def spy(*a, **kw):
        calls.append(a)
        return orig(*a, **kw)

    engine._refresh_system_prompt = spy
    return calls


def _spy_build_resources(monkeypatch):
    """Wrap turn_setup._build_resources_block to count calls, and return the list.

    The fp early-return (turn_setup.py L220-221) short-circuits BEFORE any builder work
    on a warm, unchanged-config turn, so this count must be 0. Killing the fp guard (M1)
    lets _reconcile_mcp_resources_block fall through to the builder -> count >= 1 -> the
    caller's assertion fails. (_collect_enabled_mcp_lines still runs every turn at L219
    to compute the fingerprint; it is NOT the signal — the signal is the builder, which
    only the fp guard skips.)"""
    calls = []
    orig = turn_setup._build_resources_block

    def spy(*a, **kw):
        calls.append(a)
        return orig(*a, **kw)

    monkeypatch.setattr(turn_setup, '_build_resources_block', spy)
    return calls


def _on_config():
    return {SERVER_A: _srv(desc='alpha service'), SERVER_B: _srv(desc='beta service')}


def _a_off_config():
    return {SERVER_A: _srv(desc='alpha service', enabled=False),
            SERVER_B: _srv(desc='beta service')}


class TestMcpTargetedRefresh:

    def test_fresh_session_gets_block(self, monkeypatch, tmp_path):
        """T1: unfrozen turn 1 injects the block with the configured enabled servers;
        the reconcile stamped the marker (early-returned, block absent → first-injection
        owns placement, no fight)."""
        _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance(content=NO_BLOCK_CONTENT)
        pool = _make_pool(config_version=0)
        engine = _make_engine(pool)

        _freeze(inst, pool, engine)

        content = inst.conversation[0].content
        assert '### Available MCP Servers' in content
        assert f'- **{SERVER_A}**: alpha service' in content
        assert f'- **{SERVER_B}**: beta service' in content
        assert content.count('## AVAILABLE AGENTS') == 1
        assert inst._last_seen_mcp_fp == _fingerprint()

    def test_frozen_mcp_bump_targeted_refresh(self, monkeypatch, tmp_path):
        """T2: a frozen session sees an MCP toggle WITHOUT a global config bump — the
        reconcile rewrites the existing block in place, forces exactly one rebuild, and
        the disabled server disappears (no duplicate block)."""
        cfg = _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance(content=NO_BLOCK_CONTENT)
        pool = _make_pool(config_version=0)
        engine = _make_engine(pool)

        _freeze(inst, pool, engine)
        assert inst._system_prompt_frozen
        assert f'- **{SERVER_A}**: alpha service' in inst.conversation[0].content

        calls = _spy_refresh(engine)
        cfg.write_text(json.dumps(_a_off_config()), encoding='utf-8')  # toggle A off
        _drive_setup_turn(engine, inst)

        content = inst.conversation[0].content
        assert f'- **{SERVER_A}**:' not in content
        assert f'- **{SERVER_B}**: beta service' in content
        assert content.count('## AVAILABLE AGENTS') == 1
        assert inst._last_seen_mcp_fp == _fingerprint()
        assert len(calls) >= 1  # reconcile forced ONE rebuild so the LLM sees the change

    def test_noop_push_does_not_refresh(self, monkeypatch, tmp_path):
        """T3: a no-op push (re-write the config with the IDENTICAL enabled-set) must NOT
        rewrite the block or force a rebuild. Drives the real _setup_turn ->
        _reconcile_mcp_resources_block path with a second identical push; does NOT
        hand-stamp _last_seen_mcp_fp.

        No-churn here is guaranteed by the GUARD PAIR, not a single guard: (a) the fp
        early-return (turn_setup.py L220-221) skips the rebuild branch entirely when the
        fingerprint is unchanged, and (b) the byte-identical content guard (L238) blocks
        the write+bust even if a change reaches the builder. The two mask each other in
        the no-op case, so this test pins BOTH: content unchanged, no _refresh_system_prompt
        (no bust), AND _build_resources_block never called (proves the fp guard short-
        circuited — killing M1 makes the reconcile fall through to the builder, failing
        this assertion).

        The true fingerprint-vs-counter rationale is NOT 'a counter busts a no-op push'
        (a counter would still be saved here by the content guard). It is that a
        CONTENT-DERIVED fingerprint stays correct even when config/mcp_servers.json is
        edited by a writer that never touches any counter's increment site: a counter must
        be bumped at every possible writer and silently goes stale when one is missed,
        whereas the fingerprint is recomputed from the rendered lines themselves with zero
        coupling to the write paths."""
        cfg = _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance(content=NO_BLOCK_CONTENT)
        pool = _make_pool(config_version=0)
        engine = _make_engine(pool)

        _freeze(inst, pool, engine)
        before = inst.conversation[0].content

        calls = _spy_refresh(engine)
        builder_calls = _spy_build_resources(monkeypatch)
        cfg.write_text(json.dumps(_on_config()), encoding='utf-8')  # no-op push (same set)
        _drive_setup_turn(engine, inst)

        assert inst.conversation[0].content == before  # byte-identical
        assert calls == []           # guard-pair result: no write, no bust, no rebuild
        assert builder_calls == []   # fp early-return skipped the builder work (kills M1)

    def test_byte_identical_when_unchanged_kv_safe(self, monkeypatch, tmp_path):
        """T4: two successive turns with no config change -> conv[0] byte-identical and
        the second turn is a warm cache hit (no _refresh_system_prompt call)."""
        _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance(content=NO_BLOCK_CONTENT)
        pool = _make_pool(config_version=0)
        engine = _make_engine(pool)

        _freeze(inst, pool, engine)
        after_turn1 = inst.conversation[0].content

        calls = _spy_refresh(engine)
        _drive_setup_turn(engine, inst)

        assert inst.conversation[0].content == after_turn1  # byte-identical, KV-safe
        assert calls == []  # THE rebuild discriminator: warm cache hit -> no _refresh_system_prompt call
        # Warm-state sanity only (NOT the rebuild signal — _sync_turn_cache re-stamps this field
        # to pool._config_version at the end of every completed turn, hit or rebuild alike).
        assert inst._last_config_version == pool._config_version

    def test_coalesce_rapid_toggles(self, monkeypatch, tmp_path):
        """T5: toggling A off then back on within one boundary is a NET no-op (fingerprint
        unchanged → no rewrite, no rebuild); a real toggle-off then produces one rewrite."""
        cfg = _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance(content=NO_BLOCK_CONTENT)
        pool = _make_pool(config_version=0)
        engine = _make_engine(pool)

        _freeze(inst, pool, engine)
        before = inst.conversation[0].content

        calls = _spy_refresh(engine)
        # A off then back on (net == original): only the FINAL enabled-set is observed.
        cfg.write_text(json.dumps(_a_off_config()), encoding='utf-8')
        cfg.write_text(json.dumps(_on_config()), encoding='utf-8')
        _drive_setup_turn(engine, inst)
        assert inst.conversation[0].content == before
        assert calls == []  # net no-op: no rewrite, no rebuild

        # Real toggle now.
        cfg.write_text(json.dumps(_a_off_config()), encoding='utf-8')
        _drive_setup_turn(engine, inst)
        content = inst.conversation[0].content
        assert f'- **{SERVER_A}**:' not in content
        assert f'- **{SERVER_B}**: beta service' in content
        assert len(calls) >= 1  # real change → one rebuild

    def test_restored_session_no_churn(self, monkeypatch, tmp_path):
        """T6: an unknown-vintage restore (marker cleared to None) with unchanged config
        must not churn — the rebuilt block is byte-identical to the embedded one, so the
        reconcile stamps the marker without rewriting or forcing a rebuild."""
        _isolate_mcp(monkeypatch, tmp_path, _on_config())
        inst = _make_instance(content=NO_BLOCK_CONTENT)
        pool = _make_pool(config_version=0)
        engine = _make_engine(pool)

        _freeze(inst, pool, engine)
        before = inst.conversation[0].content

        inst._last_seen_mcp_fp = None                    # simulate unknown-vintage restore
        inst._last_config_version = pool._config_version  # keep warm; isolate the reconcile's behavior

        calls = _spy_refresh(engine)
        _drive_setup_turn(engine, inst)

        assert inst.conversation[0].content == before  # no churn (byte-identical upsert)
        assert calls == []                              # no rebuild forced
        assert inst._last_seen_mcp_fp == _fingerprint()  # marker now stamped
