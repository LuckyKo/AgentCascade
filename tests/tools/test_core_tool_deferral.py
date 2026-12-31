"""BUG_0552 — opt-in core tools deferred behind tool_search.

Covers the resolver (tool_deferral), the three consumers (offer path, resources-block
prompt, tool_search catalog/search), the HARD GATE byte-identity invariant for
unaffected agents, drift (advertised ⊆ unlockable == omitted-from-functions=), session
round-trip of core unlocks, and post-compression unload/re-discover of core unlocks.
"""
import json
import types

import pytest

from agent_cascade.prompts import dna
from agent_cascade.constants import HIDDEN_OFFERED_TOOLS
from agent_cascade.engine import helpers as _h
from agent_cascade.engine.helpers import (order_offered_tool_names, _build_resources_block,
                                          _get_active_functions_from_template)
from agent_cascade.tools import tool_deferral
from agent_cascade.tools.tool_deferral import (PROTECTED_DEFERRED_TOOLS, agent_identity,
                                               deferred_core_tools, is_deferred_tool)

# Pinned set must mirror dna.DEFERRED_TOOLS exactly (test_deferred_tools_constant_matches_ticket).
# Re-synced to the committed dna.DEFERRED_TOOLS (adds copy_file/re_indent; view_media is now
# commented out in dna.py). Keep this in lockstep with the DNA version-bump hash pin — update it
# whenever dna.DEFERRED_TOOLS changes.
ALL_DEFERRED = frozenset({'call_cli_agent', 'media_gen', 'calculate',
                          'compress_context', 'copy_file', 're_indent'})


@pytest.fixture(autouse=True)
def _clean_kill_switch(monkeypatch):
    monkeypatch.delenv('AGENT_CASCADE_DEFERRED_CORE_TOOLS', raising=False)
    tool_deferral._reset_env_cache()
    yield
    tool_deferral._reset_env_cache()


def _tool(name, desc='desc'):
    return types.SimpleNamespace(function={'name': name, 'description': desc})


def _func_map(names):
    return {n: _tool(n) for n in names}


def _template(func_map=None, agent_type='coder', name='t'):
    return types.SimpleNamespace(name=name, agent_type=agent_type,
                                 function_map=func_map if func_map is not None else {})


class _Pool:
    """Minimal pool: UI-disabled map + instance/template lookup for tool_search."""

    def __init__(self, ui=None, templates=None):
        self._ui = ui or {}
        self.templates = templates if templates is not None else {}
        self.instances = {}
        self.tpl_map = {}

    def get_ui_disabled_tools_for_agent(self, name, atype):
        return set(self._ui.get((name, atype), set()))

    def get_instance(self, name):
        return self.instances.get(name)

    def get_template(self, agent_class):
        return self.tpl_map.get(agent_class)


def _instance(cls='coder', discovered=None):
    inst = types.SimpleNamespace(agent_class=cls, instance_name='i1',
                                 _discovered_mcp_tools=list(discovered or []),
                                 _unloaded_mcp_tools=[], rebuild_count=0)
    inst.request_system_prompt_rebuild = lambda: setattr(
        inst, 'rebuild_count', inst.rebuild_count + 1)
    return inst


# ── Resolver ─────────────────────────────────────────────────────────────────

def test_deferred_tools_constant_matches_ticket():
    assert set(dna.DEFERRED_TOOLS) == set(ALL_DEFERRED)
    assert not (set(dna.DEFERRED_TOOLS) & PROTECTED_DEFERRED_TOOLS)
    assert not (set(dna.DEFERRED_TOOLS) & HIDDEN_OFFERED_TOOLS)
    assert set(dna.DEFERRED_TOOLS) <= set(dna.AVAILABLE_TOOLS)


def test_resolver_disabled_filter():
    assert deferred_core_tools('t', 'coder', disabled={'calculate'}) == ALL_DEFERRED - {'calculate'}
    # The caller-resolved disabled set is used verbatim (no pool/UI fallback exists).
    assert deferred_core_tools('t', 'coder', disabled={'media_gen'}) == ALL_DEFERRED - {'media_gen'}


def test_resolver_protected_and_hidden_never_deferred(monkeypatch):
    monkeypatch.setattr(dna, 'DEFERRED_TOOLS', ['tool_search', 'list_agents', 'calculate'])
    assert deferred_core_tools('t', 'coder', disabled=set()) == frozenset({'calculate'})


def test_resolver_kill_switch_env_off(monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_DEFERRED_CORE_TOOLS', '0')
    tool_deferral._reset_env_cache()
    assert deferred_core_tools('t', 'coder', disabled=set()) == frozenset()


def test_is_deferred_tool_union():
    dc = frozenset({'calculate'})
    assert is_deferred_tool('calculate', deferred_core=dc)
    assert not is_deferred_tool('read_file', deferred_core=dc)


def test_agent_identity_falls_back_to_instance_class():
    tpl = types.SimpleNamespace(name='t', agent_type='')
    assert agent_identity(tpl, _instance(cls='security')) == ('t', 'security')
    assert agent_identity(_template(agent_type='admin'), None) == ('t', 'admin')


# ── Offer path ───────────────────────────────────────────────────────────────

def test_offer_omits_deferred_and_appends_unlocked():
    fm = _func_map({'read_file', 'calculate', 'tool_search'})
    dc = ALL_DEFERRED
    inst = _instance(discovered=[])
    assert order_offered_tool_names(fm, set(), inst, deferred_core=dc) == ['read_file', 'tool_search']
    inst._discovered_mcp_tools = ['calculate']
    assert order_offered_tool_names(fm, set(), inst, deferred_core=dc) == \
        ['read_file', 'tool_search', 'calculate']


def test_offer_disabled_precedence_over_discovery():
    fm = _func_map({'read_file', 'calculate', 'tool_search'})
    inst = _instance(discovered=['calculate'])
    assert order_offered_tool_names(fm, {'calculate'}, inst, deferred_core=ALL_DEFERRED) == \
        ['read_file', 'tool_search']


def test_offer_tail_hidden_guard(monkeypatch):
    # A discovered name that is also HIDDEN must never ride in via the tail.
    fm = _func_map({'read_file', 'list_agents'})
    inst = _instance(discovered=['list_agents'])
    offered = order_offered_tool_names(fm, set(), inst, deferred_core=frozenset({'list_agents'}))
    assert 'list_agents' not in offered


def test_offer_inert_without_tool_search():
    # No tool_search in func_map -> deferral must be inert (tool stays offered).
    fm = _func_map({'read_file', 'calculate'})
    tpl = _template(fm)
    funcs = _get_active_functions_from_template(tpl, _instance(), _Pool())
    assert {'read_file', 'calculate'} == {f['name'] for f in funcs}


def test_offer_defers_when_tool_search_present():
    fm = _func_map({'read_file', 'calculate', 'tool_search'})
    tpl = _template(fm)
    funcs = _get_active_functions_from_template(tpl, _instance(), _Pool())
    assert {'read_file', 'tool_search'} == {f['name'] for f in funcs}


# ── HARD GATE: unaffected agents are byte-identical ─────────────────────────

def test_hard_gate_resources_block_byte_identical(monkeypatch):
    monkeypatch.setattr(_h, '_collect_enabled_mcp_lines', lambda: [])
    from agent_cascade.prompts.dna import (available_agents_header, available_agent_types_label,
                                           arg_caching_pool_text, no_agents_available)
    pool = _Pool()
    # Case A: has tool_search but ZERO intersection with DEFERRED_TOOLS.
    tpl_a = _template(_func_map({'read_file', 'grep', 'tool_search', 'call_agent'}))
    expected = (available_agents_header + available_agent_types_label + no_agents_available
                + arg_caching_pool_text)
    assert _build_resources_block(pool, tpl_a) == expected
    # Case B: lacks tool_search entirely -> subsection inert even with intersection.
    tpl_b = _template(_func_map({'read_file', 'calculate'}))
    tpl_b.function_map['call_agent'] = _tool('call_agent')
    expected_b = (available_agents_header + available_agent_types_label + no_agents_available
                  + arg_caching_pool_text)
    assert _build_resources_block(pool, tpl_b) == expected_b


def test_hard_gate_offer_set_unchanged_for_unaffected(monkeypatch):
    monkeypatch.setattr(_h, '_collect_enabled_mcp_lines', lambda: [])
    fm = _func_map({'read_file', 'grep'})
    tpl = _template(fm)
    funcs = _get_active_functions_from_template(tpl, None, _Pool())
    assert ['grep', 'read_file'] == [f['name'] for f in funcs]


# ── Prompt listing + drift invariant ────────────────────────────────────────

def test_resources_block_lists_deferred_core(monkeypatch):
    monkeypatch.setattr(_h, '_collect_enabled_mcp_lines', lambda: [])
    fm = _func_map({'read_file', 'call_agent', 'tool_search', 'calculate', 'media_gen'})
    fm['calculate'].function['description'] = 'Evaluate mathematical expressions.\nSecond line ignored.'
    tpl = _template(fm)
    block = _build_resources_block(_Pool(), tpl, _instance())
    assert dna.available_deferred_core_header in block
    assert '- **calculate**: Evaluate mathematical expressions.' in block
    assert '- **media_gen**:' in block
    # First-line only + stable across turns (not unlock-state derived).
    assert 'Second line ignored' not in block


def test_drift_invariant_prompt_subset_catalog_eq_omitted(monkeypatch):
    monkeypatch.setattr(_h, '_collect_enabled_mcp_lines', lambda: [])
    fm = _func_map({'read_file', 'calculate', 'media_gen', 'tool_search'})
    tpl = _template(fm)
    inst = _instance()
    pool = _Pool()
    pool.instances['i1'] = inst
    pool.tpl_map['coder'] = tpl

    funcs = _get_active_functions_from_template(tpl, inst, pool)
    offered = {f['name'] for f in funcs}
    omitted = set(fm) - offered
    assert omitted == {'calculate', 'media_gen'}

    # Catalog (empty query) unlockable set == omitted set.
    from agent_cascade.tools.search_tools.tool_search import ToolSearch, TOOL_SEARCH_ENVELOPE_KEY, CATALOG_KEY
    res = ToolSearch().call({'query': ''}, agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    envelope = json.loads(res.strip().splitlines()[-1])
    assert set(envelope[TOOL_SEARCH_ENVELOPE_KEY][CATALOG_KEY]) == omitted
    # Prompt-advertised names ⊆ catalog-unlockable.
    block = _build_resources_block(pool, tpl, inst)
    advertised = {line.split('**')[1] for line in block.splitlines() if line.startswith('- **')}
    assert advertised <= omitted


# ── tool_search unlock / catalog behavior on CORE tools ────────────────────

def _wire_pool():
    fm = _func_map({'read_file', 'calculate', 'tool_search'})
    fm['calculate'].function['description'] = 'zzzunique evaluate math'
    tpl = _template(fm)
    inst = _instance()
    pool = _Pool()
    pool.instances['i1'] = inst
    pool.tpl_map['coder'] = tpl
    return pool, inst


def test_tool_search_unlocks_core_tool():
    from agent_cascade.tools.search_tools.tool_search import (
        ToolSearch, TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY, MATCHED_KEY)
    pool, inst = _wire_pool()
    res = ToolSearch().call({'query': 'zzzunique'}, agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    # BUG_0702: envelope-driven, not prose-pinned — single-term queries are immune to the
    # new relevance gate, so the unlock itself is asserted machine-readably.
    inner = json.loads(res.strip().splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]
    assert inner[DISCOVERED_KEY] == ['calculate']
    assert inner[MATCHED_KEY] is True
    assert inst._discovered_mcp_tools == ['calculate']
    # And the offer path now offers it.
    offered = order_offered_tool_names(pool.tpl_map['coder'].function_map, set(), inst,
                                       deferred_core=ALL_DEFERRED)
    assert 'calculate' in offered


def test_catalog_lists_core_group_and_unlocks_nothing():
    from agent_cascade.tools.search_tools.tool_search import (ToolSearch, TOOL_SEARCH_ENVELOPE_KEY,
                                                              CATALOG_KEY, DISCOVERED_KEY)
    pool, inst = _wire_pool()
    res = ToolSearch().call({'query': ''}, agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    assert '  core:' in res
    assert '- calculate:' in res
    inner = json.loads(res.strip().splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]
    assert inner[CATALOG_KEY] == ['calculate']
    assert inner[DISCOVERED_KEY] == []  # catalog unlocks nothing
    assert inst._discovered_mcp_tools == []


# ── Session round-trip + post-compression unload/re-discover ───────────────────────

def test_session_roundtrip_preserves_core_unlocks():
    from agent_cascade.llm.schema import FUNCTION, ROLE
    from agent_cascade.tools.search_tools.tool_search import (
        TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY)
    from agent_cascade.pool.session_io import _rederive_discovered_mcp_tools
    envelope = json.dumps({TOOL_SEARCH_ENVELOPE_KEY: {DISCOVERED_KEY: ['calculate', 'media_gen']}})
    messages = [{ROLE: FUNCTION, 'name': TOOL_SEARCH_ENVELOPE_KEY, 'content': envelope}]
    assert _rederive_discovered_mcp_tools(messages) == ['calculate', 'media_gen']


def test_post_compression_core_unlock_unload_and_rediscover():
    # Decision 4 (no new sweep): a core-tool unlock goes through the SAME L2
    # onload/unload machinery as an MCP tool — the consolidation unload marker can
    # drop it while unused, and a later tool_search envelope re-discovers it (reload
    # on demand). No MCP-membership special-casing; a core name is not append-only.
    from agent_cascade.llm.schema import FUNCTION, ROLE
    from agent_cascade.tools.search_tools.tool_search import (
        TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY)
    from agent_cascade.compression.handler import MCP_TOOLS_UNLOADED_MARKER
    from agent_cascade.pool.session_io import _rederive_discovered_mcp_tools

    def envelope(*names):
        return json.dumps({TOOL_SEARCH_ENVELOPE_KEY: {DISCOVERED_KEY: list(names)}})

    # 1. Unlock 'calculate', then the L2 sweep unloads it (unused) -> not offered,
    #    but surfaced in unloaded_out so the offer path stays correct after reload.
    msgs = [
        {ROLE: FUNCTION, 'name': TOOL_SEARCH_ENVELOPE_KEY, 'content': envelope('calculate')},
        {'role': 'tool', 'content': f'{MCP_TOOLS_UNLOADED_MARKER}: calculate'},
    ]
    unloaded: list = []
    assert _rederive_discovered_mcp_tools(msgs, unloaded) == []
    assert unloaded == ['calculate']

    # 2. A later tool_search re-discovers it -> offered again (reload on demand).
    msgs.append({ROLE: FUNCTION, 'name': TOOL_SEARCH_ENVELOPE_KEY, 'content': envelope('calculate')})
    unloaded2: list = []
    assert _rederive_discovered_mcp_tools(msgs, unloaded2) == ['calculate']
    assert unloaded2 == []


# ── BUG_0552 regression: discovered-then-unloaded deferred core is re-findable ────────
# The append-only `_discovered_mcp_tools` keeps a core name it once unlocked even after the
# sweep puts it in `_unloaded_mcp_tools`, so the name lives in BOTH lists. The search must
# still rank it and pop it from the unloaded tail; skipping *every* discovered name made the
# re-unlock pop structurally dead for exactly that state. Helpers `_core_both_*` build it.

def _core_both_state():
    """(func_map, pool, instance) with 'media_gen' in BOTH the append-only discovered
    history and the unloaded tail — the discovered-then-unloaded deadlock state."""
    fm = _func_map({'read_file', 'media_gen', 'tool_search'})
    fm['media_gen'].function['description'] = 'zzzmedia generate media from prompt'
    tpl = _template(fm)
    inst = _instance(discovered=['media_gen'])
    inst._unloaded_mcp_tools = ['media_gen']
    pool = _Pool()
    pool.instances['i1'] = inst
    pool.tpl_map['coder'] = tpl
    return fm, pool, inst


def test_tool_search_revives_discovered_then_unloaded_core():
    # T1 (the regression itself, core case): full ToolSearch.call must rank media_gen despite
    # the stale discovery and pop it from _unloaded_mcp_tools, without thawing conv[0] (BUG_0781).
    from agent_cascade.tools.search_tools.tool_search import (
        ToolSearch, TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY)
    fm, pool, inst = _core_both_state()
    res = ToolSearch().call({'query': 'zzzmedia'},
                            agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    inner = json.loads(res.strip().splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]
    assert 'media_gen' in inner[DISCOVERED_KEY]        # re-ranked despite the stale discovery
    assert 'media_gen' not in inst._unloaded_mcp_tools  # the re-unlock pop fired
    assert inst.rebuild_count == 0                      # BUG_0781: per-instance unlock keeps conv[0] frozen


def test_active_discovery_stays_out_of_search_candidates():
    # T2 (no over-widening): a discovered-and-NOT-unloaded core name must remain a
    # non-candidate — re-searching it is a pointless no-op that would churn the prompt cache.
    from agent_cascade.tools.search_tools.tool_search import (
        ToolSearch, TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY, MATCHED_KEY)
    fm, pool, inst = _core_both_state()
    inst._unloaded_mcp_tools = []  # active discovery, not suppressed
    res = ToolSearch().call({'query': 'zzzmedia'},
                            agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    # BUG_0702: machine-readable miss sentinel instead of the prose wording pin — the
    # candidate set is empty (sole candidate is an active discovery), so the envelope is
    # loaded=[] + matched=False and nothing thawed.
    inner = json.loads(res.strip().splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]
    assert inner[DISCOVERED_KEY] == []
    assert inner[MATCHED_KEY] is False
    assert inst.rebuild_count == 0


def test_unloaded_core_reoffered_after_reunlock():
    # T4 (re-offer round trip): suppressed from the offer tail while unloaded; offered again
    # once tool_search revives it.
    from agent_cascade.tools.search_tools.tool_search import ToolSearch
    fm, pool, inst = _core_both_state()
    assert 'media_gen' not in order_offered_tool_names(fm, set(), inst, deferred_core=ALL_DEFERRED)
    ToolSearch().call({'query': 'zzzmedia'},
                      agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    assert 'media_gen' in order_offered_tool_names(fm, set(), inst, deferred_core=ALL_DEFERRED)


def test_reload_seeded_core_unload_is_rediscoverable():
    # T5 (§3.4): session re-derive has NO is_mcp_tool filter, so a marker naming a CORE tool
    # seeds that name into the unloaded tail — exactly like an MCP name. Prove both halves: the
    # core name lands in the unloaded tail on reload, and a later tool_search revives it.
    from agent_cascade.compression.handler import MCP_TOOLS_UNLOADED_MARKER
    from agent_cascade.tools.search_tools.tool_search import (
        ToolSearch, TOOL_SEARCH_ENVELOPE_KEY, DISCOVERED_KEY)
    from agent_cascade.pool.session_io import _rederive_discovered_mcp_tools

    # 1. A real unload marker naming the CORE tool media_gen seeds it into the unloaded tail.
    #    Re-derive does not gate on is_mcp_tool, so the core name is handled like an MCP one.
    msgs = [{'role': 'tool', 'content': f'{MCP_TOOLS_UNLOADED_MARKER}: media_gen'}]
    seeded_unloaded: list = []
    assert _rederive_discovered_mcp_tools(msgs, seeded_unloaded) == []
    assert seeded_unloaded == ['media_gen']   # core name seeded, no is_mcp_tool filter

    # 2. A resumed instance carrying that unloaded tail re-discovers media_gen via tool_search,
    #    popping it from the tail so the offer path re-folds it.
    inst = _instance(discovered=[])
    inst._unloaded_mcp_tools = list(seeded_unloaded)
    fm = _func_map({'read_file', 'media_gen', 'tool_search'})
    fm['media_gen'].function['description'] = 'zzzmedia generate media from prompt'
    tpl = _template(fm)
    pool = _Pool()
    pool.instances['i1'] = inst
    pool.tpl_map['coder'] = tpl
    res = ToolSearch().call({'query': 'zzzmedia'},
                            agent_obj=types.SimpleNamespace(pool=pool), agent_instance_name='i1')
    inner = json.loads(res.strip().splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]
    assert 'media_gen' in inner[DISCOVERED_KEY]
    assert 'media_gen' not in inst._unloaded_mcp_tools
