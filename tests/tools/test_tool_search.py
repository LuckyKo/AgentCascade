# Copyright 2023 The Qwen team, Alibaba Group. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Scoped tests for the deferred-tool (MCP) discovery BM25 ranker + JSON result envelope.

Constants are imported from the module under test (single source of truth; no magic values
per AGENTS.md §Test discipline)."""

import json

import pytest

from agent_cascade.tools.mcp_manager import MCPManager
from agent_cascade.tools.search_tools.tool_search import (
    _CATALOG_DESC_LEN,
    _CATALOG_MAX,
    CATALOG_KEY,
    COUNT_KEY,
    DISCOVERED_KEY,
    MATCHED_KEY,
    MISSING_KEY,
    TOOL_SEARCH_ENVELOPE_KEY,
    TRUNCATED_KEY,
    ToolSearch,
    _tokenize,
    rank_deferred_tools,
)


def test_tokenize_splits_identifier_boundaries():
    # AC MCP names embed the server inline (server-tool); the tokenizer must split on '-'/'_'.
    tokens = _tokenize('srv-read_file')
    assert {'srv', 'read', 'file'} <= set(tokens)


def test_name_match_beats_repeated_text_mentions():
    # A query term in the NAME (weighted _NAME_WEIGHT times IDF) must outrank one mentioned
    # many times in the description only.
    docs = [
        {'name': 'srv-look', 'text': 'search search search search search search window'},
        {'name': 'srv-search', 'text': 'nothing related here at all'},
    ]
    ranked = rank_deferred_tools('search', docs, limit=5)
    assert ranked[0] == 'srv-search'


def test_exact_name_query_ranks_first():
    docs = [
        {'name': 'other-search', 'text': 'search search'},
        {'name': 'srv-search', 'text': 'a search tool'},
    ]
    # Whole-name exact query -> 'srv-search' first despite the other doc mentioning the term.
    ranked = rank_deferred_tools('srv-search', docs, limit=5)
    assert ranked[0] == 'srv-search'


def test_local_name_after_dash_bonus_applied():
    # The tool whose full local name (after the last '-') is fully covered by the query wins.
    docs = [
        {'name': 'srv-do-thing', 'text': 'performs the thing'},
        {'name': 'misc-thing', 'text': 'does a thing'},
    ]
    ranked = rank_deferred_tools('do thing', docs, limit=5)
    assert ranked[0] == 'srv-do-thing'


def test_empty_query_returns_empty():
    assert rank_deferred_tools('', [{'name': 'a', 'text': 'b'}], limit=5) == []


def test_no_matching_docs_returns_empty():
    assert rank_deferred_tools('zzzz', [{'name': 'a', 'text': 'b'}], limit=5) == []


def test_limit_is_honored():
    docs = [{'name': f'x-tool{i}', 'text': 'tool'} for i in range(10)]
    limit = 3
    ranked = rank_deferred_tools('tool', docs, limit=limit)
    assert len(ranked) == limit


def test_envelope_is_trailing_parseable_json():
    loaded = ['srv-a', 'srv-b']
    result = ToolSearch()._format_result(loaded, 'human-readable preamble line')
    # The last line must be standalone-valid JSON carrying the documented envelope shape.
    last_line = result.splitlines()[-1]
    parsed = json.loads(last_line)
    assert parsed[TOOL_SEARCH_ENVELOPE_KEY][DISCOVERED_KEY] == loaded


def test_call_without_context_returns_empty_envelope():
    # No agent_obj.pool / instance resolvable -> degrade to an empty envelope, never raise.
    result = ToolSearch().call({'query': 'anything'})
    parsed = json.loads(result.splitlines()[-1])
    assert parsed[TOOL_SEARCH_ENVELOPE_KEY][DISCOVERED_KEY] == []


# ── Catalog-mode helpers ──────────────────────────────────────────────────────────────
# Fakes stand in for the dispatch context only; the REAL ToolSearch instance runs its
# call()/_catalog/_format_result so catalog logic is genuinely exercised (not stubbed).


class _FakeTool:
    def __init__(self, name, description):
        self.name = name
        self.function = {
            'name': name,
            'description': description,
            'parameters': {'type': 'object', 'properties': {}},
        }


class _FakeTemplate:
    def __init__(self, function_map):
        self.function_map = function_map


class _FakePool:
    def __init__(self, instance, template):
        self._instance = instance
        self._template = template

    def get_instance(self, name):
        return self._instance if name == self._instance.instance_name else None

    def get_template(self, agent_class):
        return self._template


class _FakeAgentObj:
    """Stands in for the engine: tool_dispatcher passes agent_obj=engine (which has .pool)."""
    def __init__(self, pool):
        self.pool = pool


def _make_instance(name='inst'):
    import time
    from agent_cascade.agent_instance import AgentInstance
    now = time.monotonic()
    return AgentInstance(
        instance_name=name, agent_class='coder', conversation=[],
        created_at=now, last_activity=now, latest_marker_index=0,
    )


def _make_context(tools):
    """Wire a resolvable (agent_obj, instance_name, instance) from {name: description}.

    Returns the instance too so callers can assert ``_discovered_mcp_tools`` is unchanged
    in catalog mode (no unlock)."""
    func_map = {name: _FakeTool(name, desc) for name, desc in tools.items()}
    inst = _make_instance()
    agent_obj = _FakeAgentObj(_FakePool(inst, _FakeTemplate(func_map)))
    return agent_obj, inst.instance_name, inst


def _envelope_inner(result):
    """The trailing JSON line, unwrapped to the tool_search envelope body."""
    return json.loads(result.splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]


def _message(result):
    """Everything except the trailing JSON envelope line."""
    return '\n'.join(result.splitlines()[:-1])


@pytest.fixture
def registered_mcp():
    """Add names to MCPManager._registered_tool_names, restoring the original contents on
    teardown. _registered_tool_names is a CLASS-level set — leaking names would poison the
    MCP predicate for every other test module (cross-test leak)."""
    original = set(MCPManager._registered_tool_names)

    def register(*names):
        MCPManager._registered_tool_names.update(names)
        return names

    yield register
    MCPManager._registered_tool_names.clear()
    MCPManager._registered_tool_names.update(original)


def test_catalog_lists_all_mcp_tools_and_unlocks_nothing(registered_mcp):
    registered_mcp('alpha-read', 'alpha-write', 'beta-search')
    # core-calc is NOT registered -> is_mcp_tool False -> must not appear in the catalog.
    tools = {
        'alpha-read': 'Read a file from disk.',
        'alpha-write': 'Write a file to disk.',
        'beta-search': 'Search the codebase.',
        'core-calc': 'not an mcp tool',
    }
    agent_obj, inst_name, inst = _make_context(tools)
    # Pre-seed one already-discovered tool: the catalog lists ALL MCP tools (discovered or
    # not) and must leave this list untouched (no unlock).
    inst._discovered_mcp_tools = ['beta-search']
    before = list(inst._discovered_mcp_tools)

    result = ToolSearch().call({'query': ''}, agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == []
    assert inner[CATALOG_KEY] == ['alpha-read', 'alpha-write', 'beta-search']
    assert inner[COUNT_KEY] == 3
    assert inner[TRUNCATED_KEY] is False
    # No unlock happened in catalog mode.
    assert inst._discovered_mcp_tools == before


def test_catalog_message_groups_by_server(registered_mcp):
    registered_mcp('alpha-read', 'alpha-write', 'beta-search')
    tools = {
        'alpha-read': 'Read a file from disk.',
        'alpha-write': 'Write a file to disk.',
        'beta-search': 'Search the codebase.',
    }
    agent_obj, inst_name, _ = _make_context(tools)
    # All-whitespace query also triggers catalog mode.
    result = ToolSearch().call({'query': '   '}, agent_obj=agent_obj, agent_instance_name=inst_name)
    body = _message(result)

    assert 'Available deferred tools (3 across 2 group(s)):' in body
    assert '  alpha:' in body
    assert '  beta:' in body
    assert '    - alpha-read: Read a file from disk.' in body
    assert '    - alpha-write: Write a file to disk.' in body
    assert '    - beta-search: Search the codebase.' in body


def test_catalog_description_handling_multiline_truncated_empty(registered_mcp):
    registered_mcp('srv-multi', 'srv-long', 'srv-empty')
    long_desc = 'x' * (_CATALOG_DESC_LEN + 30)
    tools = {
        'srv-multi': 'first line only\nsecond line must not appear',
        'srv-long': long_desc,
        'srv-empty': '',
    }
    agent_obj, inst_name, _ = _make_context(tools)
    result = ToolSearch().call({'query': ''}, agent_obj=agent_obj, agent_instance_name=inst_name)
    body = _message(result)

    # (a) Multi-line description -> only the stripped first line appears.
    assert '    - srv-multi: first line only' in body
    assert 'second line must not appear' not in body
    # (b) Description longer than _CATALOG_DESC_LEN -> exactly that many chars + ellipsis.
    assert f'    - srv-long: {long_desc[:_CATALOG_DESC_LEN]}…' in body
    assert long_desc not in body
    # (c) Empty description -> the ': desc' suffix is omitted (exact line, no colon).
    assert '    - srv-empty' in body.splitlines()
    assert '    - srv-empty:' not in body


def test_catalog_groups_preserve_insertion_order(registered_mcp):
    # Names chosen so alphabetical order differs from insertion order, proving the grouping
    # pins function_map insertion order (first-seen server order + within-server order), not
    # a re-sort.
    order = ['zeta-b', 'alpha-x', 'zeta-a', 'alpha-y']
    registered_mcp(*order)
    tools = {n: 'a tool' for n in order}
    agent_obj, inst_name, _ = _make_context(tools)
    result = ToolSearch().call({'query': ''}, agent_obj=agent_obj, agent_instance_name=inst_name)
    lines = _message(result).splitlines()

    def index_of(prefix):
        return next(i for i, line in enumerate(lines) if line.startswith(prefix))

    # Server headers in first-seen order: zeta before alpha (alphabetical would flip this).
    assert index_of('  zeta:') < index_of('  alpha:')
    # Within zeta: b before a (alphabetical would flip this).
    assert index_of('    - zeta-b') < index_of('    - zeta-a')
    # Within alpha: x before y.
    assert index_of('    - alpha-x') < index_of('    - alpha-y')


def test_catalog_no_dash_name_uses_whole_name_as_server(registered_mcp):
    # Spec edge case: a tool name with no '-' separator -> server is the whole name.
    registered_mcp('standalone')
    tools = {'standalone': 'a tool with no server prefix'}
    agent_obj, inst_name, _ = _make_context(tools)
    result = ToolSearch().call({'query': ''}, agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)
    body = _message(result)

    assert inner[CATALOG_KEY] == ['standalone']
    assert '  standalone:' in body
    assert '    - standalone: a tool with no server prefix' in body


def test_catalog_truncates_at_cap(registered_mcp):
    total = _CATALOG_MAX + 5
    names = [f'alpha-tool{i}' for i in range(total)]
    registered_mcp(*names)
    tools = {n: 'a generic tool' for n in names}
    agent_obj, inst_name, _ = _make_context(tools)

    result = ToolSearch().call({'query': ''}, agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[TRUNCATED_KEY] is True
    assert len(inner[CATALOG_KEY]) == _CATALOG_MAX
    assert inner[COUNT_KEY] == total
    assert f'[+{total - _CATALOG_MAX} more not shown' in _message(result)


def test_catalog_with_no_mcp_tools_reports_empty_not_missing(registered_mcp):
    # func_map has only a core tool -> zero MCP tools. Catalog was REQUESTED (empty query),
    # so the keys ARE present with empty values — distinct from search mode, which omits them.
    tools = {'core-calc': 'not an mcp tool'}
    agent_obj, inst_name, _ = _make_context(tools)

    result = ToolSearch().call({'query': ''}, agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[CATALOG_KEY] == []
    assert inner[COUNT_KEY] == 0
    assert inner[TRUNCATED_KEY] is False
    assert 'No deferred tools are currently enabled.' in _message(result)


def test_search_mode_still_unlocks_and_omits_catalog_keys(registered_mcp):
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}
    agent_obj, inst_name, inst = _make_context(tools)

    result = ToolSearch().call({'query': 'read file', 'limit': 1},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == ['srv-readfile']
    assert inst._discovered_mcp_tools == ['srv-readfile']  # discovered grew (unlock happened)
    # Search mode never requests a catalog -> the catalog keys are absent (the None-vs-[]
    # discriminator: here requested=False, in the no-mcp test requested=True with empty lists).
    assert CATALOG_KEY not in inner
    assert COUNT_KEY not in inner
    assert TRUNCATED_KEY not in inner


def test_envelope_always_carries_loaded_key(registered_mcp):
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}

    search_obj, search_name, _ = _make_context(tools)
    search_inner = _envelope_inner(ToolSearch().call(
        {'query': 'read', 'limit': 1}, agent_obj=search_obj, agent_instance_name=search_name))
    catalog_obj, catalog_name, _ = _make_context(tools)
    catalog_inner = _envelope_inner(ToolSearch().call(
        {'query': ''}, agent_obj=catalog_obj, agent_instance_name=catalog_name))

    assert DISCOVERED_KEY in search_inner
    assert DISCOVERED_KEY in catalog_inner
    assert catalog_inner[DISCOVERED_KEY] == []


# ── Relevance acceptance gate (BUG_0702) ────────────────────────────────────────────


def test_gate_drops_weak_multi_term_hit():
    # The ticket's pathological case: a multi-term query whose high-IDF term matches NO
    # doc; the three docs survive only on the shared throwaway term 'common' (tiny IDF
    # mass) and must ALL be gated out — [] instead of least-wrong top-5.
    docs = [
        {'name': 'alpha-tool1', 'text': 'common alpha thing'},
        {'name': 'beta-tool2', 'text': 'common beta thing'},
        {'name': 'gamma-tool3', 'text': 'common gamma thing'},
    ]
    assert rank_deferred_tools('common zzztool', docs, limit=5) == []


def test_gate_never_drops_single_term_query():
    # Tiny-corpus hazard guard (load-bearing for the gate design): with ONE candidate, a
    # unique text-only term has df/n_docs == 1.0, so a naive document-frequency gate would
    # call it 'generic' and drop the ONLY genuine hit. The relative-IDF floor is immune:
    # the single matched term carries the whole query's IDF mass (ratio 1.0).
    docs = [{'name': 'srv-widget', 'text': 'zzzunique text-only mention'}]
    assert rank_deferred_tools('zzzunique', docs, limit=5) == ['srv-widget']


def test_gate_keeps_multi_term_coverage():
    # Rule 2: >=2 covered query terms passes regardless of term rarity; the weak docs
    # (single low-mass term each) still fall out.
    docs = [
        {'name': 'alpha-tool1', 'text': 'common alpha thing'},
        {'name': 'beta-tool2', 'text': 'common beta thing'},
        {'name': 'gamma-tool3', 'text': 'common gamma thing'},
    ]
    assert rank_deferred_tools('common alpha', docs, limit=5) == ['alpha-tool1']


def test_gate_keeps_single_name_term_hit_below_floor():
    # Rule 3: covered==1 with the term IN the name is name-locked and kept even when its
    # IDF mass is below the floor (the 'misc-thing' half of the local-name-bonus fixture).
    docs = [
        {'name': 'alpha-common', 'text': 'zzz unrelated filler'},
        {'name': 'beta-other', 'text': 'common other filler'},
    ]
    assert rank_deferred_tools('common zzztool', docs, limit=5) == ['alpha-common']


# ── Machine-readable match sentinel (BUG_0702) ──────────────────────────────────────


def test_call_weak_hit_returns_sentinel_and_unlocks_nothing(registered_mcp):
    # Same corpus as test_gate_drops_weak_multi_term_hit, driven through call(): the
    # envelope must say machine-readable miss, and no side of the unlock seam may fire.
    registered_mcp('alpha-tool1', 'beta-tool2', 'gamma-tool3')
    tools = {
        'alpha-tool1': 'common alpha thing',
        'beta-tool2': 'common beta thing',
        'gamma-tool3': 'common gamma thing',
    }
    agent_obj, inst_name, inst = _make_context(tools)
    inst._discovered_mcp_tools = []
    # Pre-arm the toolset-change seam state. AgentInstance is a slotted dataclass, so
    # request_system_prompt_rebuild cannot be monkey-spied per instance; observe its
    # side effects instead (the method sets _system_prompt_frozen=False /
    # _last_config_version=-1). A miss must leave both intact = no thaw fired.
    inst._system_prompt_frozen = True
    inst._last_config_version = 7

    result = ToolSearch().call({'query': 'common zzztool'},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == []
    assert inner[MATCHED_KEY] is False           # sentinel: searched, nothing relevant
    assert MISSING_KEY not in inner              # search mode never requests `missing`
    assert CATALOG_KEY not in inner
    assert inst._discovered_mcp_tools == []      # nothing unlocked
    assert (inst._system_prompt_frozen, inst._last_config_version) == (True, 7)  # no thaw


def test_call_strong_hit_unlocks_and_reports_matched_true(registered_mcp):
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}
    agent_obj, inst_name, inst = _make_context(tools)

    result = ToolSearch().call({'query': 'read file', 'limit': 1},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == ['srv-readfile']
    assert inner[MATCHED_KEY] is True
    assert inst._discovered_mcp_tools == ['srv-readfile']  # discovery grew


def test_catalog_and_nocontext_envelopes_omit_sentinel_keys(registered_mcp):
    # Backward-compat guard: catalog mode (and {} → catalog) and the unwired no-context
    # degrade must stay byte-shaped as before BUG_0702 — no MATCHED_KEY / MISSING_KEY.
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}
    agent_obj, inst_name, _ = _make_context(tools)

    for params in ({'query': ''}, {}):
        inner = _envelope_inner(ToolSearch().call(
            params, agent_obj=agent_obj, agent_instance_name=inst_name))
        assert CATALOG_KEY in inner              # confirms this is catalog mode
        assert MATCHED_KEY not in inner
        assert MISSING_KEY not in inner

    noctx_inner = _envelope_inner(ToolSearch().call({'query': 'anything'}))
    assert noctx_inner[DISCOVERED_KEY] == []
    assert MATCHED_KEY not in noctx_inner
    assert MISSING_KEY not in noctx_inner


# ── Exact-names mode (BUG_0702) ─────────────────────────────────────────────────────


def test_names_mode_unlocks_exact_name(registered_mcp):
    registered_mcp('srv-readfile', 'srv-writefile')
    tools = {'srv-readfile': 'read a file from disk',
             'srv-writefile': 'write a file to disk'}
    agent_obj, inst_name, inst = _make_context(tools)

    result = ToolSearch().call({'names': ['srv-readfile']},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == ['srv-readfile']
    assert inner[MATCHED_KEY] is True
    assert inner[MISSING_KEY] == []
    assert inst._discovered_mcp_tools == ['srv-readfile']  # only the named tool unlocked


def test_names_mode_separator_fold_resolves(registered_mcp):
    # Request `dev_radius` against a registered `dev-radius` (and the reverse) — the
    # resolution must use _normalize_name, the same fold the ranker uses for exact.
    registered_mcp('dev-radius', 'misc_x')
    tools = {'dev-radius': 'radius ops', 'misc_x': 'x ops'}
    agent_obj, inst_name, _ = _make_context(tools)
    inner = _envelope_inner(ToolSearch().call(
        {'names': ['dev_radius']}, agent_obj=agent_obj, agent_instance_name=inst_name))
    assert inner[DISCOVERED_KEY] == ['dev-radius']
    assert inner[MISSING_KEY] == []

    agent_obj2, inst_name2, _ = _make_context(tools)
    inner2 = _envelope_inner(ToolSearch().call(
        {'names': ['misc-x']}, agent_obj=agent_obj2, agent_instance_name=inst_name2))
    assert inner2[DISCOVERED_KEY] == ['misc_x']


def test_names_mode_reports_missing(registered_mcp):
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}
    agent_obj, inst_name, inst = _make_context(tools)

    result = ToolSearch().call({'names': ['srv-readfile', 'no-such-tool']},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == ['srv-readfile']   # hit still unlocked
    assert inner[MATCHED_KEY] is True
    assert inner[MISSING_KEY] == ['no-such-tool']      # miss reported explicitly
    assert inst._discovered_mcp_tools == ['srv-readfile']


def test_names_mode_all_missing_returns_sentinel_and_unlocks_nothing(registered_mcp):
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}
    agent_obj, inst_name, inst = _make_context(tools)
    inst._discovered_mcp_tools = []
    inst._system_prompt_frozen = True
    inst._last_config_version = 7

    result = ToolSearch().call({'names': ['no-such']},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == []
    assert inner[MATCHED_KEY] is False
    assert inner[MISSING_KEY] == ['no-such']
    assert inst._discovered_mcp_tools == []
    assert (inst._system_prompt_frozen, inst._last_config_version) == (True, 7)  # no thaw


def test_names_mode_already_active_is_noop(registered_mcp):
    # Pinned design decision (plan Q2): loaded = found (incl. already-active), so
    # re-derivation replay is idempotent; already-active names must NOT append, thaw,
    # or reorder the discovered list (no prompt-cache churn).
    registered_mcp('srv-readfile')
    tools = {'srv-readfile': 'read a file from disk'}
    agent_obj, inst_name, inst = _make_context(tools)
    inst._discovered_mcp_tools = ['srv-readfile']
    inst._system_prompt_frozen = True
    inst._last_config_version = 7

    result = ToolSearch().call({'names': ['srv-readfile']},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == ['srv-readfile']
    assert inner[MATCHED_KEY] is True
    assert inner[MISSING_KEY] == []
    assert inst._discovered_mcp_tools == ['srv-readfile']  # unchanged — no churn
    assert (inst._system_prompt_frozen, inst._last_config_version) == (True, 7)  # no thaw


def test_names_mode_beats_fuzzy_query(registered_mcp):
    # Precedence: names wins over query; only the named tool is resolved/unlocked.
    registered_mcp('srv-readfile', 'srv-writefile')
    tools = {'srv-readfile': 'read a file', 'srv-writefile': 'write a file'}
    agent_obj, inst_name, inst = _make_context(tools)

    result = ToolSearch().call({'query': 'file', 'names': ['srv-readfile']},
                               agent_obj=agent_obj, agent_instance_name=inst_name)
    inner = _envelope_inner(result)

    assert inner[DISCOVERED_KEY] == ['srv-readfile']
    assert inst._discovered_mcp_tools == ['srv-readfile']


if __name__ == '__main__':
    import pytest
    raise SystemExit(pytest.main([__file__]))
