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

"""Scoped tests for post-compression unload of unused MCP (deferred) tools (v0.15.6).

Design under test (mark-based unload grace + a single queued marker notification):
  - unmarking: the tool-dispatch path discards every MCP invocation whose dispatch
    returns a result (success or error result alike) from
    ``agent_instance._mcp_tools_marked_for_unload`` (engine/tool_execution.py).
  - hook: ``compression/core.py:_unload_unused_mcp_tools`` unloads discovered MCP
    tools still marked from a previous compression and not named in the summary,
    then marks every tool still loaded, announcing ONE
    ``[SYSTEM] MCP_TOOLS_UNLOADED`` marker queued onto the next tool result (zero new
    conversation messages).
  - offer guard: ``engine/helpers.py:order_offered_tool_names`` skips ``_unloaded_mcp_tools``
    names, with ``__all_mcp_tools__`` sentinel precedence and core tools untouched.
  - reload: ``pool/session_io._rederive_discovered_mcp_tools`` re-derives discovery strictly
    from the ``tool_search`` envelope (role=function + name=tool_search), then applies the
    unload marker via an exact-prefix scan of ANY function-result content line (LWW).

Deferred membership is MCPManager.is_mcp_tool, so fake MCP names are registered in
``MCPManager._registered_tool_names`` (save/restore) to drive the real code path."""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cascade import settings
from agent_cascade.agent_instance import AgentInstance
from agent_cascade.compression.handler import (CompressionHandler,
                                                MCP_TOOLS_UNLOADED_MARKER)
from agent_cascade.compression.core import (_consolidate_markers,
                                            _maybe_unload_unused_mcp_tools as _maybe_unload_unused,
                                            _unload_unused_mcp_tools as _unload_unused)
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.engine.helpers import order_offered_tool_names
from agent_cascade.pool.session_io import _rederive_discovered_mcp_tools
from agent_cascade.tools.mcp_manager import MCPManager
from agent_cascade.tools.search_tools.tool_search import (
    DISCOVERED_KEY,
    TOOL_SEARCH_ENVELOPE_KEY,
)


@pytest.fixture(autouse=True)
def _disable_stack_swap_gate(monkeypatch):
    # S6 (BUG_0345) flipped ENABLE_STACK_SWAP to True, exposing run-loop/state_builder
    # code paths that assume a real pool (turn-boundary gate + display_name branch read
    # pool.instances). These tests use pool doubles, so disable the flag to take the
    # pre-S6 code path (full rationale: test_skill_generation.py).
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)


class _registered_mcp:
    """Registers fake names as MCP tools, restoring on exit (process-global class state)."""

    def __init__(self, *names):
        self.names = names

    def __enter__(self):
        MCPManager._registered_tool_names.update(self.names)
        return self

    def __exit__(self, *exc):
        for name in self.names:
            MCPManager._registered_tool_names.discard(name)
        return False


class _FakeTool:
    def __init__(self, name, description='a tool'):
        self.name = name
        self.function = {
            'name': name,
            'description': description,
            'parameters': {'type': 'object', 'properties': {}},
        }


def _func_map(names):
    return {n: _FakeTool(n) for n in names}


def _offered(inst, names):
    """Public observer for discovered/unloaded state: the offered tool list.

    A name is offered iff it is discovered, present in the func map, MCP, and
    not unloaded (engine/helpers.order_offered_tool_names). Offered order is
    discovery order."""
    return order_offered_tool_names(_func_map(names), set(), instance=inst)


def _drained_pending(inst):
    """Public observer for the pending-notification queue: drain it into a
    tool result (the production drain seam) and return the drained lines."""
    drained = CompressionHandler(None)._drain_pending_into_tool_result(inst, 'base')
    return drained.split('\n\n')[1:] if drained != 'base' else []


def _make_instance(name='inst'):
    now = time.monotonic()
    return AgentInstance(
        instance_name=name, agent_class='coder', conversation=[],
        created_at=now, last_activity=now, latest_marker_index=0,
    )


def _loaded(names):
    """One tool_search result message (load envelope) in log order."""
    import json
    envelope = json.dumps({TOOL_SEARCH_ENVELOPE_KEY: {DISCOVERED_KEY: list(names)}})
    return {'role': 'function', 'name': TOOL_SEARCH_ENVELOPE_KEY,
            'content': 'unlocked\n' + envelope}


def _marker(names, tool_name='some_tool'):
    """A drained unload marker: the queued notification landed inside an ARBITRARY
    tool result's FUNCTION content (not a tool_search message), on its own line.
    The re-derive must catch it by exact prefix, name-agnostically."""
    return {'role': 'function', 'name': tool_name,
            'content': 'tool result body\n' + f'{MCP_TOOLS_UNLOADED_MARKER}: {', '.join(names)}'}


class _ReunlockTemplate:
    """Minimal template double — ``tool_search`` context resolution needs only ``function_map``."""
    def __init__(self, function_map):
        self.function_map = function_map


class _ReunlockPool:
    """Minimal pool double for ``tool_search`` context: instance-by-name + template lookup."""
    def __init__(self, instance, template):
        self._instance = instance
        self._template = template

    def get_instance(self, name):
        return self._instance if name == self._instance.instance_name else None

    def get_template(self, agent_class):
        return self._template


class _ReunlockAgentObj:
    """Minimal agent_obj double carrying only the pool (``tool_search``'s context input)."""
    def __init__(self, pool):
        self.pool = pool


# ── Knob / inert-when-off ──────────────────────────────────────────────────────

def test_knob_defaults_off():
    assert settings.UNLOAD_UNUSED_TOOLS_POST_COMPRESSION is False


def test_offer_inert_without_unloaded_field():
    # An instance carrying no _unloaded_mcp_tools (e.g. the 33 pre-existing offer tests) is
    # byte-identical: the guard's getattr default makes unload a no-op.
    inst = SimpleNamespace(_discovered_mcp_tools=['srv-a'], instance_name='i')
    fmap = _func_map(['core_a', 'srv-a'])
    with _registered_mcp('srv-a'):
        offered = order_offered_tool_names(fmap, set(), instance=inst)
    assert offered == ['core_a', 'srv-a']


# ── Offer-path skip guard ──────────────────────────────────────────────────────

def test_unloaded_name_suppressed_from_offer():
    inst = SimpleNamespace(_discovered_mcp_tools=['srv-a', 'srv-b'],
                           _unloaded_mcp_tools=['srv-b'], instance_name='i')
    with _registered_mcp('srv-a', 'srv-b'):
        offered = order_offered_tool_names(_func_map(['core_a', 'srv-a', 'srv-b']), set(), instance=inst)
    assert offered == ['core_a', 'srv-a']


def test_sentinel_precedence_over_unloaded():
    # Non-vacuous: srv-a is unloaded, srv-b is discovered but NOT unloaded. With no sentinel,
    # srv-b is genuinely offered (proves the offer path CAN emit srv-b and that srv-a's absence
    # there is the unload guard, not an empty offer). With the sentinel, srv-b — which is NOT
    # unloaded — is blocked too, so the sentinel path (folded into disabled before the unloaded
    # skip) is what suppresses it, proving the two mechanisms do not conflate.
    inst = SimpleNamespace(_discovered_mcp_tools=['srv-a', 'srv-b'],
                           _unloaded_mcp_tools=['srv-a'], instance_name='i')
    fmap = _func_map(['core_a', 'srv-a', 'srv-b'])
    with _registered_mcp('srv-a', 'srv-b'):
        baseline = order_offered_tool_names(fmap, set(), instance=inst)
        blocked = order_offered_tool_names(fmap, {'__all_mcp_tools__'}, instance=inst)
    assert baseline == ['core_a', 'srv-b']   # srv-a suppressed by unload guard; srv-b offered
    assert blocked == ['core_a']             # sentinel suppresses the whole tail, incl. non-unloaded srv-b


def test_unload_only_touches_mcp_core_untouched():
    inst = SimpleNamespace(_discovered_mcp_tools=['srv-a', 'srv-b'],
                           _unloaded_mcp_tools=['srv-a', 'core_x'], instance_name='i')
    # core_x is NOT an MCP tool; listing it in _unloaded_mcp_tools must not suppress it from the
    # sorted core head (the guard only ever filters the discovered-tail loop).
    with _registered_mcp('srv-a', 'srv-b'):
        offered = order_offered_tool_names(_func_map(['core_x', 'srv-a', 'srv-b']), set(), instance=inst)
    assert 'core_x' in offered


# ── Re-derive: reload survival (make-or-break seam) ────────────────────────────

def test_rederive_marker_honored_no_resurrection():
    messages = [_loaded(['srv-a', 'srv-b']), _marker(['srv-b'])]
    out_unl = []
    discovered = _rederive_discovered_mcp_tools(messages, out_unl)
    assert discovered == ['srv-a']
    assert out_unl == ['srv-b']


def test_rederive_preserves_discovery_order():
    messages = [_loaded(['srv-zeta', 'srv-alpha']), _loaded(['srv-beta', 'srv-zeta'])]
    discovered = _rederive_discovered_mcp_tools(messages)
    assert discovered == ['srv-zeta', 'srv-alpha', 'srv-beta']


def test_rederive_marker_of_never_discovered_is_noop():
    # A marker naming a tool never discovered yields neither offer nor unloaded entry — but it is
    # recorded as unloaded (present-removed) without resurrecting it into the offered set.
    messages = [_loaded(['srv-a']), _marker(['srv-nope'])]
    out_unl = []
    discovered = _rederive_discovered_mcp_tools(messages, out_unl)
    assert discovered == ['srv-a']
    assert 'srv-nope' not in discovered
    assert out_unl == ['srv-nope']  # phantom name is recorded as unloaded (present-removed) without joining the offered set


def test_rederive_strict_envelope_filter_ignores_user_decoy():
    # The DISCOVERY envelope must NOT be honored from an arbitrary USER message — only
    # role=function + name=tool_search unlocks tools. (The MARKER scan IS name-agnostic; the
    # envelope filter is deliberately strict. This test pins the ENVELOPE filter.)
    import json
    decoy = json.dumps({TOOL_SEARCH_ENVELOPE_KEY: {DISCOVERED_KEY: ['srv-a']}})
    messages = [{'role': 'user', 'name': None, 'content': 'note\n' + decoy}]
    discovered = _rederive_discovered_mcp_tools(messages)
    assert discovered == []   # decoy must be ignored


def test_rederive_marker_then_reunlock_reoffers_last_writer_wins():
    # After a marker unloads srv-b, a LATER tool_search load envelope re-offers it.
    messages = [_loaded(['srv-a', 'srv-b']), _marker(['srv-b']), _loaded(['srv-b'])]
    out_unl = []
    discovered = _rederive_discovered_mcp_tools(messages, out_unl)
    assert discovered == ['srv-a', 'srv-b']
    assert out_unl == []


def test_rederive_colocated_marker_and_reunlock_envelope_offers():
    # MAJOR 1 regression. The handler queues an unload marker onto the NEXT tool result; when that
    # tool result IS a tool_search, the drained marker (queued at compression) and that call's
    # re-unlock envelope (produced after) co-locate in ONE function message. Chronology is
    # marker-then-envelope, so the envelope must win and srv-co stays OFFERED. Pre-fix (envelope-add
    # then marker-discard per message) the name was suppressed — the unsafe over-suppression.
    import json as _json
    envelope = _json.dumps({TOOL_SEARCH_ENVELOPE_KEY: {DISCOVERED_KEY: ['srv-co']}})
    colocated = {'role': 'function', 'name': TOOL_SEARCH_ENVELOPE_KEY,
                 'content': f'result body\n{MCP_TOOLS_UNLOADED_MARKER}: srv-co\n{envelope}'}
    out_unl = []
    discovered = _rederive_discovered_mcp_tools([colocated], out_unl)
    assert discovered == ['srv-co']
    assert out_unl == []
    # Control: the SAME message minus the re-unlock envelope leaves srv-co unloaded (so the test
    # above is not vacuously "everything offered").
    marker_only = {'role': 'function', 'name': TOOL_SEARCH_ENVELOPE_KEY,
                   'content': f'result body\n{MCP_TOOLS_UNLOADED_MARKER}: srv-co'}
    out_unl2 = []
    assert _rederive_discovered_mcp_tools([marker_only], out_unl2) == []
    assert out_unl2 == ['srv-co']


def test_marker_seq_discriminator_makes_identical_reunload_unique():
    # MINOR 3 regression. After an unload and an in-memory re-unlock (as tool_search pops the name),
    # unloading the IDENTICAL set must emit a DISTINCT marker line — otherwise the exact-text dedup
    # guard in the unload seam drops it and the names over-offer on reload.
    with _registered_mcp('srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-b']
        # Compression 1: mark only. Compression 2: still marked -> unloaded -> marker #1.
        _unload_unused(inst, inst.instance_name, 'unrelated')
        _unload_unused(inst, inst.instance_name, 'unrelated')
        # Re-unlock srv-b in memory exactly as the tool_search POP does.
        inst._unloaded_mcp_tools.remove('srv-b')
        # Two more compressions: mark only, then the IDENTICAL set {srv-b} unloaded
        # again -> must be a NEW, unique line (#2), not deduped against marker #1.
        _unload_unused(inst, inst.instance_name, 'unrelated')
        _unload_unused(inst, inst.instance_name, 'unrelated')
        lines = _drained_pending(inst)
        assert len(lines) == 2
        assert lines[0] != lines[1]
        assert lines[1] == f'{MCP_TOOLS_UNLOADED_MARKER} #2: srv-b'
        # Each line parses independently (discriminator stripped) and unloads srv-b.
        for ln in lines:
            msgs = [_loaded(['srv-b']),
                    {'role': 'function', 'name': 'some_tool', 'content': 'body\n' + ln}]
            _u = []
            d = _rederive_discovered_mcp_tools(msgs, _u)
            assert d == [] and _u == ['srv-b']


def test_rederive_into_real_agentinstance_seeds_both_fields():
    # Mirrors the exact session_io.py reload assignment on a real slots=True instance.
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        messages = [_loaded(['srv-a', 'srv-b']), _marker(['srv-b'])]
        _unloaded_out = []
        inst._discovered_mcp_tools = _rederive_discovered_mcp_tools(messages, _unloaded_out)
        inst._unloaded_mcp_tools = _unloaded_out
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a']


# ── compression/core unload seam + queued marker notification ──────────────────

def _pool(instance):
    """Minimal pool double for the L1-cadence gate. ``.settings`` is the real settings module so a
    monkeypatched UNLOAD_UNUSED_TOOLS_POST_COMPRESSION drives the pool-safe env fallback;
    get_instance resolves the target instance (the gate fetches it by name)."""
    return SimpleNamespace(settings=settings, get_instance=lambda name: instance)


def _unload(instance, summary_text, marked=None):
    """Run the real core.py unload seam. Returns the instance."""
    if marked is not None:
        instance._mcp_tools_marked_for_unload = set(marked)
    _unload_unused(instance, instance.instance_name, summary_text)
    return instance


def _probe_unload(inst, names):
    """Probe the marked set via one more unload pass: with an unrelated
    summary, exactly the still-marked tools unload. Returns
    (offered_after, drained_pending_after) — the public effect of the marks."""
    inst._discovered_mcp_tools = list(names)
    _unload_unused(inst, inst.instance_name, 'unrelated')
    return _offered(inst, names), _drained_pending(inst)


def test_handler_unloads_still_marked_keeps_unmarked():
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        # srv-a was unmarked by a dispatch since the last compression; srv-b is
        # still marked and not named in the summary.
        _unload(inst, 'summary mentions unrelated work', marked={'srv-b'})
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a']
        # Probe: only srv-a was re-marked (srv-b's mark was discarded on unload).
        assert _probe_unload(inst, ['srv-a', 'srv-b']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-b', f'{MCP_TOOLS_UNLOADED_MARKER} #2: srv-a'])


def test_handler_queues_one_marker_zero_new_messages():
    # Contract: exactly ONE notification is queued and ZERO conversation messages are added.
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        before = len(inst.conversation)
        _unload(inst, 'unrelated', marked={'srv-b'})
        pending = _drained_pending(inst)
        assert len(pending) == 1
        # First unload on a fresh instance → discriminator #1 (makes re-unloads unique — MINOR 3).
        assert pending[0] == f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-b'
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a']
        # Zero new conversation messages — the marker drains into a future tool result.
        assert len(inst.conversation) == before


def test_handler_keeps_tool_named_in_summary():
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        # Both marked, but srv-b is named verbatim in the summary -> exempt; srv-a unloaded.
        _unload(inst, 'kept using srv-b in the compressed window', marked={'srv-a', 'srv-b'})
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-b']
        # Probe: srv-b stayed marked, srv-a's mark was discarded on unload.
        assert _probe_unload(inst, ['srv-a', 'srv-b']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a', f'{MCP_TOOLS_UNLOADED_MARKER} #2: srv-b'])


def test_handler_summary_substring_is_not_a_keep():
    # Word-boundary keep-signal: a discovered name that is only a SUBSTRING of a longer
    # summary token must NOT be kept (discriminates the \b regex from a plain-substring swap,
    # which would keep 'log' because 'catalog' contains it).
    with _registered_mcp('log', 'srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['log', 'srv-a']
        _unload(inst, 'the catalog was compressed', marked={'log', 'srv-a'})
        assert _offered(inst, ['log', 'srv-a']) == []


def test_handler_all_kept_emits_no_marker_leaves_marks_intact():
    # Nothing unloaded when the only marked tool is named in the summary; marks stay.
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a']
        _unload(inst, 'srv-a in the summary', marked={'srv-a'})
        assert _offered(inst, ['srv-a']) == ['srv-a']
        assert _drained_pending(inst) == []   # nothing announced
        # Probe: srv-a stayed marked (named in summary) -> next pass unloads it.
        assert _probe_unload(inst, ['srv-a']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a'])


def test_handler_first_compression_marks_all_unloads_none():
    # First compression after load: nothing is marked yet, so mark all, unload none.
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        _unload(inst, 'unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a', 'srv-b']
        assert _drained_pending(inst) == []
        # Probe: first pass marked both -> next pass unloads both.
        assert _probe_unload(inst, ['srv-a', 'srv-b']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a, srv-b'])


def test_handler_mark_use_remark_unload_lifecycle():
    # Mark -> use (unmark) -> re-mark -> unload on third compression.
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a', 'srv-b']  # first pass marks only
        assert _drained_pending(inst) == []
        # srv-a dispatched between compressions: unmark it, srv-b stays marked.
        inst._mcp_tools_marked_for_unload.discard('srv-a')
        _unload_unused(inst, inst.instance_name, 'still unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a']
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-b']
        _unload_unused(inst, inst.instance_name, 'unrelated again')
        assert _offered(inst, ['srv-a', 'srv-b']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #2: srv-a']


def test_handler_empty_discovered_no_marker_marks_unchanged():
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = []
        inst._mcp_tools_marked_for_unload = {'srv-a'}
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == []
        assert _drained_pending(inst) == []
        # Probe (discovered now seeded): srv-a's pre-existing mark survives the no-op pass.
        assert _probe_unload(inst, ['srv-a']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a'])


def test_handler_does_not_mutate_func_map_or_discovery_history():
    # Dispatch decoupling: unload suppresses only the offered set. Discovery history stays intact
    # (separate axis), so the name still resolves via func_map and re-unlock is just a pop.
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        _unload(inst, 'no mentions', marked={'srv-b'})
        # Discovery history intact: srv-a still offered, srv-b only suppressed.
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a']
        fmap = _func_map(['srv-a', 'srv-b'])
        assert 'srv-b' in fmap  # still resolvable for dispatch
        inst._unloaded_mcp_tools.remove('srv-b')
        with _registered_mcp('srv-a', 'srv-b'):
            offered = order_offered_tool_names(fmap, set(), instance=inst)
        assert 'srv-b' in offered


# ── Knob gating through the real wrapper ───────────────────────────────────────

def test_maybe_wrapper_noop_when_knob_off(monkeypatch):
    # Off => zero work: no notification queued, marks untouched, no unload.
    monkeypatch.setattr(settings, 'UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', False)
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        inst._mcp_tools_marked_for_unload = {'srv-a'}
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a', 'srv-b']
        assert _drained_pending(inst) == []
        # Probe with knob on: marks untouched (only srv-a) -> srv-a unloads, srv-b only marked.
        monkeypatch.setattr(settings, 'UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', True)
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-b']
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a']


def test_maybe_wrapper_runs_when_knob_on(monkeypatch):
    monkeypatch.setattr(settings, 'UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', True)
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']
        # First gated compression marks only, unloads nothing.
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a', 'srv-b']
        assert _drained_pending(inst) == []
        # Probe: first gated pass marked both -> second pass unloads both.
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a, srv-b']


def test_l1_mark_lifecycle_used_between_survives(monkeypatch):
    """Unload runs on the L1 cadence (compress_context step 13b drives this exact gated
    wrapper). Mark-based grace:
      L1 #1 — mark only, nothing unloaded.
      dispatch srv-a between L1s — unmarks srv-a.
      L1 #2 — srv-b still marked -> unloaded; srv-a re-marked.
      L1 #3 — srv-a still marked -> unloaded with marker #2."""
    monkeypatch.setattr(settings, 'UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', True)
    with _registered_mcp('srv-a', 'srv-b'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a', 'srv-b']

        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated summary')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a', 'srv-b']
        assert _drained_pending(inst) == []

        used, calls, resp = _drive_dispatch(inst, 'srv-a', 'ok')
        assert used is True and calls == ['srv-a'] and resp == 1

        _maybe_unload_unused(_pool(inst), inst.instance_name, 'still unrelated')
        assert _offered(inst, ['srv-a', 'srv-b']) == ['srv-a']
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-b']

        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated again')
        assert _offered(inst, ['srv-a', 'srv-b']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #2: srv-a']


# ── Unmark guard: drives the REAL engine/tool_execution.py dispatch ────────────
# The fragile seam is ToolExecMixin._dispatch_single_tool:
#     if _dispatched and MCPManager.is_mcp_tool(tool_name):
#         instance._mcp_tools_marked_for_unload.discard(tool_name)
# These tests drive that REAL method — no predicate reimplementation. A Harness
# subclasses ExecutionEngine (which composes ToolExecMixin, so
# _execute_detected_tools IS the production guard body — pinned by the __func__
# identity check below) and stubs ONLY its collaborators. The real _detect_tool,
# the real _detect_tool_result_failure heuristic, the real _format_tool_dispatch_error
# (exception path) and the guard itself all run unoverridden.

class _FakeDispatcher:
    """Stands in for ToolDispatcher and records what was dispatched. ``result`` is
    either a string the tool returns or a zero-arg callable that raises, to drive
    BOTH failure shapes the guard sees (failure-string vs dispatcher-crash)."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def execute_tool(self, instance, tool_name, tool_args, llm_messages, **kwargs):
        self.calls.append(tool_name)
        if callable(self.result):
            return self.result()
        return self.result


class _Harness(ExecutionEngine):
    """Bare ExecutionEngine that exists only to run one tool dispatch end-to-end.
    __init__ deliberately does NOT call super().__init__(); it wires only the
    collaborators _execute_detected_tools touches between method entry and the
    guard (and its finally/epilogue). Every overridden method is a collaborator we
    do not want to execute — none of them is the guard region."""

    def __init__(self, dispatcher_result):
        self.pool = SimpleNamespace(
            is_paused=lambda: False,
            wait_if_paused=lambda timeout=1.0: None,
            get_instance=lambda name: None,   # nothing is_terminated to propagate
            settings=SimpleNamespace(cache_threshold_chars=100000),
            telemetry=None,                   # real _telemetry() -> None -> skipped
        )
        self.compression_handler = None       # falsy -> finally skips _postprocess_tool_result
        self.tool_dispatcher = _FakeDispatcher(dispatcher_result)

    def _resolve_tool_policy(self, instance):
        return (None, set(), {})

    def _scan_tool_batch_indices(self, turn_output, inst_name):
        return ([], [], [])

    def _is_terminal_stop(self, inst_name):
        return False

    def _is_suspended_by_compression(self, inst_name):
        return False

    def _is_stopped(self, inst_name):
        return False

    def _auto_deny_reason(self, template, disabled_tools, function_map, tool_name):
        return None  # no deny -> real dispatch path proceeds to execute_tool

    def _cache_tool_output(self, instance_name, tool_name, output, threshold=1000):
        return None  # cache side effect not relevant to the guard

    def _append_and_log(self, instance, message):
        return None  # log/conv side effect not relevant to the guard

    def _run_deferred_state_restore_safety_nets(self, instance, inst_name, **kwargs):
        return None  # epilogue net, unrelated to tracking

    def _proactive_compression_check(self, *args, **kwargs):
        return None  # epilogue check, unrelated to tracking


def _drive_dispatch(instance, tool_name, dispatcher_result):
    """Run the REAL _execute_detected_tools for a single tool call on a real
    AgentInstance. Returns (used_any_tool, dispatcher_calls, response_len).

    The returned witnesses (used_any_tool True, one dispatcher call, one FUNCTION
    result appended to response) prove the dispatch actually reached the guard
    region — so a result that leaves a pre-marked field marked reflects the GUARD's
    decision (exception or non-MCP) and not a silently skipped dispatch."""
    harness = _Harness(dispatcher_result)
    # A dict message with a function_call -> the REAL _detect_tool returns (True, tool_name, ...).
    turn_output = [{'role': 'assistant', 'content': '',
                    'function_call': {'name': tool_name, 'arguments': '{}'},
                    'extra': {'function_id': 'fc-1'}}]
    response = []
    used_any = harness._execute_detected_tools(
        instance, instance.instance_name, turn_output, list(turn_output), [], response)
    return used_any, harness.tool_dispatcher.calls, len(response)


def test_real_dispatch_unmarks_mcp_on_returned_failure():
    # A called-but-failed dispatch (error-first-line result flagged by the real
    # _detect_tool_result_failure) still unmarks a pre-marked tool.
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._mcp_tools_marked_for_unload = {'srv-a'}
        used, calls, resp = _drive_dispatch(inst, 'srv-a', 'Error: simulated tool failure')
        assert used is True and calls == ['srv-a'] and resp == 1   # witness: dispatched
        # Probe: dispatch unmarked srv-a -> next pass marks only (offered, no drain).
        assert _probe_unload(inst, ['srv-a']) == (['srv-a'], [])


def test_real_dispatch_mark_survives_dispatcher_exception():
    # The guard must also skip when execute_tool RAISES: the crash is laundered into an
    # 'Error: ...' string by the real _format_tool_dispatch_error and flagged as failure,
    # so the mark survives despite a real, reached dispatch.
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._mcp_tools_marked_for_unload = {'srv-a'}

        def _boom():
            raise RuntimeError('simulated dispatcher crash')

        used, calls, resp = _drive_dispatch(inst, 'srv-a', _boom)
        assert used is True and calls == ['srv-a'] and resp == 1   # witness: dispatched + reached guard
        # Probe: crash never unmarks -> next pass unloads srv-a.
        assert _probe_unload(inst, ['srv-a']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a'])


def test_real_dispatch_never_unmarks_non_mcp_tools():
    # A non-MCP core tool that SUCCEEDS must not touch the unload universe. core_x is not
    # registered as MCP, so the real MCPManager.is_mcp_tool returns False at the guard.
    inst = _make_instance()
    inst._mcp_tools_marked_for_unload = {'srv-a'}
    used, calls, resp = _drive_dispatch(inst, 'core_x', 'core ok')
    assert used is True and calls == ['core_x'] and resp == 1      # witness: dispatched + succeeded
    # Probe: non-MCP dispatch never unmarked srv-a -> next pass unloads srv-a.
    with _registered_mcp('srv-a'):
        assert _probe_unload(inst, ['srv-a']) == ([], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a'])


def test_real_dispatch_unmarks_per_instance_independent():
    # Two real slots=True AgentInstances keep their own mark sets; a dispatch on one
    # unmarks only its own instance (each drives the real guard independently).
    with _registered_mcp('srv-a', 'srv-b'):
        parent = _make_instance(name='parent')
        child = _make_instance(name='child')
        parent._mcp_tools_marked_for_unload = {'srv-a', 'srv-b'}
        child._mcp_tools_marked_for_unload = {'srv-a', 'srv-b'}
        _drive_dispatch(parent, 'srv-a', 'ok')
        _drive_dispatch(child, 'srv-b', 'ok')
        # Probes: each instance unloads only the still-marked one.
        assert _probe_unload(parent, ['srv-a', 'srv-b']) == (['srv-a'], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-b'])
        assert _probe_unload(child, ['srv-a', 'srv-b']) == (['srv-b'], [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a'])



# ── Re-unlock POP driven by the REAL ToolSearch ────────────────────────────────

def test_reunlock_pop_driven_by_real_tool_search():
    # The re-unlock POP path in tool_search must run through the REAL ToolSearch, not a mirror.
    # A tool previously unloaded post-compression, then re-discovered by a fresh search, must be
    # popped from _unloaded_mcp_tools (or the offer guard would suppress it forever).
    import json as _json
    from agent_cascade.tools.search_tools.tool_search import ToolSearch

    mcp_name = 'srv-pop-reunlock'
    fm = {mcp_name: _FakeTool(mcp_name, 'read a file from disk')}
    with _registered_mcp(mcp_name):
        inst = _make_instance()
        inst._discovered_mcp_tools = []  # fresh search — only ACTIVE (not-unloaded) discoveries are skipped
        inst._unloaded_mcp_tools = [mcp_name]  # suppressed by the offer guard
        # Suppressed before the search.
        assert order_offered_tool_names(fm, set(), instance=inst) == []

        agent_obj = _ReunlockAgentObj(_ReunlockPool(inst, _ReunlockTemplate(fm)))
        result = ToolSearch().call(
            {'query': 'read file from disk', 'limit': 1},
            agent_obj=agent_obj, agent_instance_name=inst.instance_name,
        )
        # The search re-discovered it (envelope lists it) and the POP removed it from the tail.
        assert _json.loads(result.splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY][DISCOVERED_KEY] == [mcp_name]
        # And it is offered again (proves the pop from _unloaded_mcp_tools).
        assert order_offered_tool_names(_func_map([mcp_name]), set(), instance=inst) == [mcp_name]


def test_reunlock_refinds_discovered_then_unloaded_mcp():
    # BUG_0552 regression, MCP parity: the deadlock is the name living in BOTH
    # _discovered_mcp_tools and _unloaded_mcp_tools (append-only discovery never clears).
    # Unlike test_reunlock_pop_driven_by_real_tool_search (which empties discovered first and
    # so sidesteps the bug), this keeps the stale discovery and proves the search still revives it.
    import json as _json
    from agent_cascade.tools.search_tools.tool_search import ToolSearch

    mcp_name = 'srv-both-deadlock'
    fm = {mcp_name: _FakeTool(mcp_name, 'zzztool generate')}
    with _registered_mcp(mcp_name):
        inst = _make_instance()
        inst._discovered_mcp_tools = [mcp_name]  # stale discovery — the deadlock trigger
        inst._unloaded_mcp_tools = [mcp_name]
        # Suppressed from the offer tail before the search.
        assert mcp_name not in order_offered_tool_names(fm, set(), instance=inst)
        ao = _ReunlockAgentObj(_ReunlockPool(inst, _ReunlockTemplate(fm)))
        result = ToolSearch().call({'query': 'zzztool', 'limit': 1},
                                   agent_obj=ao, agent_instance_name=inst.instance_name)
        inner = _json.loads(result.strip().splitlines()[-1])[TOOL_SEARCH_ENVELOPE_KEY]
        assert mcp_name in inner[DISCOVERED_KEY]      # re-ranked despite the stale discovery
        # And it is offered again (proves the re-unlock pop fired).
        assert mcp_name in order_offered_tool_names(fm, set(), instance=inst)


# ── L1-cadence placement (regression guards, BUG_0704) ──
_CORE_SRC = (Path(__file__).resolve().parent.parent / 'agent_cascade' / 'compression' / 'core.py')
# Exact call-site text. The def line has a different arg list, so this literal matches ONLY the call.
_UNLOAD_CALL = '_maybe_unload_unused_mcp_tools(agent_pool, target_agent_name, generated_summary)'
# BUG_0704: the SOLE call must sit directly under step-13b's `if not dry_run:` L1-success gate
# (fires on every L1 summarize). Indentation-sensitive so the disambiguating multi-line literal
# cannot match step-14's `if not dry_run:` (which is followed by `try:`, not the call).
_L1_GATED_CALL = ('        if not dry_run:\n'
                  '            ' + _UNLOAD_CALL)
# The PRE-BUG_0704 placement: a second call gated on `if consolidated:` in step 14. Must be GONE —
# keeping it (or reverting step 13b back into that branch) would double-clear the LRU window and
# double-announce whenever an L1 compress_context also consolidates.
_CONSOLIDATED_GATED_CALL = ('                    if consolidated:\n'
                            '                        ' + _UNLOAD_CALL)


@pytest.mark.blackbox_exempt('JWB: Q3 structure guard — sole call-site placement of _maybe_unload_unused_mcp_tools inside LLM-boundary compress_context (step 13b vs step 14); no black-box drive exists')
def test_mcp_unload_fires_on_l1_success_path_not_consolidation_gate():
    """Source-drift guard (BUG_0704): the deferred-MCP unload must be called EXACTLY once in core.py
    and sit directly under the L1 success gate `if not dry_run:` (step 13b), so it fires on every
    successful L1 summarize. The pre-BUG_0704 step-14 `if consolidated:` gate must be GONE: reverting
    the call into that branch (the old L2-only behavior) OR leaving a second, consolidation-gated call
    site (which would double-clear the LRU window / double-announce when L2 also runs) both fail here.
    """
    src = _CORE_SRC.read_text(encoding='utf-8')
    # Exactly one call site → a compress_context that also consolidates can never run a second unload.
    assert src.count(_UNLOAD_CALL) == 1, (
        'expected exactly one _maybe_unload_unused_mcp_tools call site in core.py, '
        f"found {src.count(_UNLOAD_CALL)}")
    # The sole call must sit directly under step-13b's `if not dry_run:` L1-success gate.
    assert _L1_GATED_CALL in src, (
        'the unload call must sit directly under `if not dry_run:` at the L1 success path (step 13b) — '
        'it must fire on every L1 summarize, not only when L2 consolidation runs')
    # Regression guard against the pre-BUG_0704 L2-only placement.
    assert _CONSOLIDATED_GATED_CALL not in src, (
        'the unload must NOT be gated on `if consolidated:` — BUG_0704 moved it to the L1 cadence; '
        'a consolidation-gated call would double-clear the window and double-announce')


def test_consolidate_markers_returns_false_on_abort():
    """Behavioral guard for the consolidation bool contract: an aborted consolidation (here, target
    instance not found — no marker roll-up committed) must return False, so step 14 reports the
    roll-up outcome honestly (`'aborted'` log line) rather than treating a no-op consolidation as a
    success. (BUG_0704 note: the unused-tool unload no longer rides this boolean — it fires on the
    L1 cadence in step 13b — but the bool still drives the consolidation-outcome log.)
    """
    pool = SimpleNamespace(get_instance=lambda name: None)
    assert _consolidate_markers(pool, 'no-such-instance-name') is False


# ── Mark-based unload acceptance ──────────────────────────────────────────────

def test_acceptance_just_unlocked_survives_first_then_drops_second():
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a']
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == ['srv-a']
        assert _drained_pending(inst) == []
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a']


def test_acceptance_used_between_survives_and_is_remarked():
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a']
        _unload_unused(inst, inst.instance_name, 'unrelated')
        used, calls, resp = _drive_dispatch(inst, 'srv-a', 'ok')
        assert used is True and calls == ['srv-a'] and resp == 1
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == ['srv-a']  # used between -> re-marked, not unloaded
        assert _drained_pending(inst) == []
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a']


def test_acceptance_reunlocked_gets_fresh_grace_cycle():
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a']
        _unload_unused(inst, inst.instance_name, 'unrelated')
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a']
        inst._unloaded_mcp_tools.remove('srv-a')
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == ['srv-a']  # fresh grace: re-marked, not unloaded
        assert _drained_pending(inst) == []
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #2: srv-a']


def test_acceptance_fresh_child_starts_unmarked():
    inst = _make_instance(name='child')
    with _registered_mcp('srv-a'):
        inst._discovered_mcp_tools = ['srv-a']
        # First pass marks only (fresh child starts unmarked) -> still offered, no drain.
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == ['srv-a']
        assert _drained_pending(inst) == []
        # Second pass unloads (first pass marked it).
        _unload_unused(inst, inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == []
        assert _drained_pending(inst) == [f'{MCP_TOOLS_UNLOADED_MARKER} #1: srv-a']


def test_acceptance_knob_off_no_marks_no_unload_across_two(monkeypatch):
    monkeypatch.setattr(settings, 'UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', False)
    with _registered_mcp('srv-a'):
        inst = _make_instance()
        inst._discovered_mcp_tools = ['srv-a']
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == ['srv-a']
        assert _drained_pending(inst) == []
        # Probe with knob on: knob-off passes marked nothing -> first on-pass marks only.
        monkeypatch.setattr(settings, 'UNLOAD_UNUSED_TOOLS_POST_COMPRESSION', True)
        _maybe_unload_unused(_pool(inst), inst.instance_name, 'unrelated')
        assert _offered(inst, ['srv-a']) == ['srv-a']
        assert _drained_pending(inst) == []


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__]))
