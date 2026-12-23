"""Focused tests for the cost/token-budget feature — Slices 3 & 4.

Slice 3: the ``call_agent`` completion message is enriched with elapsed time, the child's
generated (completion-only) tokens and total cost — INCLUDING all its sub-agents (walked
via ``_child_instances``).

Slice 4: ``system_info`` surfaces a compact self-scoped Budget/Cost block — present only
when this instance carries a ``token_budget`` or its endpoint is priced, absent otherwise.

Explicit fakes (no MagicMock auto-attr) so a block that is wrongly absent can never
double-false-pass: the present-test asserts the exact rendered lines, the absent-test
asserts the block header is gone while a sibling line still renders.
"""

import re

from agent_cascade import child_runner as child_runner_mod
from agent_cascade.child_runner import _format_elapsed, _format_result, _sum_subtree_tokens_and_cost, run_child_core
from agent_cascade.tools.custom.system_info import SystemInfo


# ── Shared explicit fakes ───────────────────────────────────────────────────


class _FakeInst:
    """Stands in for AgentInstance: only the fields the token-walk reads."""

    def __init__(self, name, children=None):
        self.instance_name = name
        self._child_instances = list(children or [])
        self.is_terminated = False


class _FakeTelemetry:
    """Stands in for the telemetry accumulator reads (Slice 2 API).

    ``totals``: name -> total tokens. ``cost``: None (all unpriced) or name -> float
    (missing names are unpriced -> None), mirroring get_instance_cost's None semantics.
    """

    def __init__(self, totals=None, cost=None, generated=None):
        self._totals = totals or {}
        self._cost = cost
        self._generated = generated

    @staticmethod
    def _key(inst):
        return inst if isinstance(inst, str) else getattr(inst, 'instance_name', '')

    def get_instance_total_tokens(self, inst):
        return self._totals.get(self._key(inst), 0)

    def get_instance_generated_tokens(self, inst):
        # Slice-3 walker reads the completion-only view. Served from a dedicated
        # ``generated`` dict when provided (so a test can make generated < total),
        # else falls back to _totals (total == generated for the simple cases).
        if self._generated is not None:
            return self._generated.get(self._key(inst), 0)
        return self._totals.get(self._key(inst), 0)

    def get_instance_cost(self, inst):
        if self._cost is None:
            return None
        return self._cost.get(self._key(inst))


class _FakePool:
    """Minimal pool for the Slice-3 token walk + status check.

    ``instance_loggers`` mirrors the real ``pool.instance_loggers`` shape (name -> logger with
    ``.log_path``); default empty so ``_resolve_child_log_path`` falls back to its unexact
    search-hint and no ``Log:`` line is appended unless a test opts in (BUG_0691).
    """

    def __init__(self, by_name, telemetry, instance_loggers=None):
        self._by_name = by_name
        self.telemetry = telemetry
        self.stopped = False
        self.terminated_instances = set()
        self._halted_instances = set()
        self._compression_halted = set()
        self.instance_loggers = instance_loggers or {}

    def get_instance(self, name):
        return self._by_name.get(name)


class _FakeLogger:
    """Stands in for a per-instance logger: only ``log_path`` is read by
    ``_resolve_child_log_path`` (BUG_0691)."""

    def __init__(self, log_path):
        self.log_path = log_path


class _FakeEngine:
    def __init__(self, inst, conv):
        self._inst = inst
        self._conv = conv

    def _create_and_run_agent(self, *args, **kwargs):
        return self._inst, self._conv


class _MutatingEngine(_FakeEngine):
    """Engine stand-in that applies a mutation in ``_create_and_run_agent`` before
    returning, simulating the child run accumulating generated tokens (the
    per-instance lifetime accumulator advancing during the call)."""

    def __init__(self, inst, conv, on_run):
        super().__init__(inst, conv)
        self._on_run = on_run

    def _create_and_run_agent(self, *args, **kwargs):
        self._on_run()
        return self._inst, self._conv


# ── Slice 3 — elapsed formatting ────────────────────────────────────────────


def test_format_elapsed_under_minute():
    assert _format_elapsed(0.4) == '0s'
    assert _format_elapsed(11.6) == '12s'
    assert _format_elapsed(59.4) == '59s'


def test_format_elapsed_minutes():
    assert _format_elapsed(60) == '1m 0s'
    assert _format_elapsed(192) == '3m 12s'
    assert _format_elapsed(3600) == '60m 0s'


# ── Slice 3 — completion message shape ──────────────────────────────────────


def test_format_result_completed_enriched():
    out = _format_result('code_worker', 'done', elapsed_s=192.3, generated_tokens=42190)
    assert out == "[Agent 'code_worker' Completed in 3m 12s, generated: 42,190 tok]:\ndone"


def test_format_result_completed_enriched_with_cost():
    out = _format_result('code_worker', 'done', elapsed_s=192.3,
                         generated_tokens=42190, total_cost=0.0123)
    assert out == "[Agent 'code_worker' Completed in 3m 12s, generated: 42,190 tok, cost: $0.0123]:\ndone"


def test_format_result_cost_omitted_when_unpriced():
    # total_cost 0.0 (nothing priced) -> no cost segment, even with generated tokens.
    out = _format_result('code_worker', 'done', elapsed_s=192.3,
                         generated_tokens=42190, total_cost=0.0)
    assert out == "[Agent 'code_worker' Completed in 3m 12s, generated: 42,190 tok]:\ndone"


def test_format_result_legacy_shape_without_metrics():
    # Omitting elapsed/tokens keeps the exact legacy Completed] suffix (no callers break).
    out = _format_result('code_worker', 'done')
    assert out == "[Agent 'code_worker' Completed]:\ndone"


# ── BUG_0521: sub-agent labeling on the completion tag ───────────────────


def test_format_result_incl_subagents_suffix():
    """When the child spawned sub-agents, the tag must say (incl. sub-agents)
    so the caller knows the generated count is a subtree total, not just the
    child's own visible reply (BUG_0521)."""
    out = _format_result('orchestrator', 'done', elapsed_s=192.3,
                         generated_tokens=42190, total_cost=0.0123,
                         incl_subagents=True)
    assert '(incl. sub-agents)' in out, 'subtree total must be labeled'
    assert out == ("[Agent 'orchestrator' Completed in 3m 12s, "
                   'generated: 42,190 tok (incl. sub-agents), cost: $0.0123]:\ndone')


def test_format_result_leaf_no_subagents_suffix():
    """A leaf child (no sub-agents) must NOT show the (incl. sub-agents)
    qualifier — the count is its own output only."""
    out = _format_result('leaf_worker', 'done', elapsed_s=60.0,
                         generated_tokens=1500,
                         incl_subagents=False)
    assert '(incl. sub-agents)' not in out
    assert out == "[Agent 'leaf_worker' Completed in 1m 0s, generated: 1,500 tok]:\ndone"


# ── Slice 3 — sub-tree token summation (incl. descendants) ──────────────────


def test_sum_subtree_tokens_includes_descendants():
    # root -> (a -> c), b ; every node counted exactly once.
    root = _FakeInst('root', children=['a', 'b'])
    a = _FakeInst('a', children=['c'])
    b = _FakeInst('b', children=[])
    c = _FakeInst('c', children=[])
    pool = _FakePool(
        {'root': root, 'a': a, 'b': b, 'c': c},
        _FakeTelemetry(totals={'root': 10, 'a': 20, 'b': 30, 'c': 40}),
    )
    # No cost configured -> 0.0; generated is the 10+20+30+40 subtree sum.
    assert _sum_subtree_tokens_and_cost(pool, root) == (100, 0.0)


def test_sum_subtree_tokens_and_cost_sums_priced_descendants():
    root = _FakeInst('root', children=['a'])
    a = _FakeInst('a', children=[])
    pool = _FakePool(
        {'root': root, 'a': a},
        _FakeTelemetry(totals={'root': 10, 'a': 20}, cost={'root': 0.05, 'a': 0.05}),
    )
    # 0.05 + 0.05 == 0.1 exactly in float; generated 10+20 = 30.
    assert _sum_subtree_tokens_and_cost(pool, root) == (30, 0.1)


def test_sum_subtree_uses_generated_not_total():
    # generated < total proves the walker reads the completion-only view (a silent
    # revert to total_tokens would yield 3000, not 300).
    root = _FakeInst('root', children=['a'])
    a = _FakeInst('a', children=[])
    pool = _FakePool(
        {'root': root, 'a': a},
        _FakeTelemetry(totals={'root': 1000, 'a': 2000},
                       generated={'root': 100, 'a': 200}),
    )
    assert _sum_subtree_tokens_and_cost(pool, root) == (300, 0.0)


def test_format_result_omits_cost_when_below_display_precision():
    # A priced-but-tiny cost (0.00004) would render "$0" -> omitted, not a misleading zero.
    out = _format_result('code_worker', 'done', elapsed_s=192.3,
                         generated_tokens=42190, total_cost=0.00004)
    assert out == "[Agent 'code_worker' Completed in 3m 12s, generated: 42,190 tok]:\ndone"


# ── BUG_0691: carry the resolved child log path on the success path ──────────


def test_format_result_appends_log_path_after_body():
    """log_path renders as a trailing ``Log: <path>`` line AFTER the result body."""
    out = _format_result('code_worker', 'final answer', log_path='N:/work/logs/coder_x_2026.jsonl')
    assert out == "[Agent 'code_worker' Completed]:\nfinal answer\nLog: N:/work/logs/coder_x_2026.jsonl"


def test_format_result_without_log_path_has_no_log_line():
    """Omitting log_path leaves the legacy shape byte-identical (no ``Log:`` line)."""
    out = _format_result('code_worker', 'done')
    assert '\nLog:' not in out
    assert out == "[Agent 'code_worker' Completed]:\ndone"


def test_format_result_log_path_on_stopped_and_terminated_branches():
    """The tail appends on all three branches (Completed / Stopped / Terminated)."""
    stopped = _format_result('w', 'body', was_stopped=True, log_path='/logs/w.jsonl')
    terminated = _format_result('w', 'body', was_terminated=True, log_path='/logs/w.jsonl')
    assert stopped == "[Agent 'w' Stopped]: Execution was stopped by user.\nbody\nLog: /logs/w.jsonl"
    assert terminated == "[Agent 'w' Terminated]:\nbody\nLog: /logs/w.jsonl"


def test_run_child_core_success_appends_resolved_log_path(monkeypatch):
    """run_child_core resolves the child's exact log path through pool.instance_loggers and
    surfaces it as a trailing Log: line on the success path (BUG_0691)."""
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'answer')

    inst = _FakeInst('logged_worker')
    log_path = 'N:/work/AgentWorkspace/logs/coder_logged_worker_20260101.jsonl'
    pool = _FakePool(
        {'logged_worker': inst},
        _FakeTelemetry(generated={'logged_worker': 10}),
        instance_loggers={'logged_worker': _FakeLogger(log_path)},
    )
    engine = _FakeEngine(inst, [{'role': 'assistant', 'content': 'answer'}])

    out = run_child_core(engine, pool, 'coder', 'logged_worker', {}, 'parent', 1)

    # The exact resolved path must be present and be the last line (not a search hint).
    assert out.endswith(f'\nLog: {log_path}'), out
    assert 'search for' not in out


def test_run_child_core_omits_log_path_when_unresolvable(monkeypatch):
    """When pool.instance_loggers has no entry the success result carries NO Log: line
    (the unexact search-hint must not leak onto the success path)."""
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'answer')

    inst = _FakeInst('nologic_worker')
    pool = _FakePool({'nologic_worker': inst}, _FakeTelemetry(generated={'nologic_worker': 10}))
    engine = _FakeEngine(inst, [{'role': 'assistant', 'content': 'answer'}])

    out = run_child_core(engine, pool, 'coder', 'nologic_worker', {}, 'parent', 1)

    assert '\nLog:' not in out
    assert 'search for' not in out
    assert out.startswith("[Agent 'nologic_worker' Completed in ")


def test_sum_subtree_tokens_cycle_safe():
    # back-edges (root->root, a->root) must not double-count or loop.
    root = _FakeInst('root', children=['root', 'a'])
    a = _FakeInst('a', children=['root'])
    pool = _FakePool({'root': root, 'a': a}, _FakeTelemetry(totals={'root': 10, 'a': 20}))
    assert _sum_subtree_tokens_and_cost(pool, root) == (30, 0.0)


def test_sum_subtree_tokens_none_when_no_telemetry():
    pool = _FakePool({'root': _FakeInst('root')}, telemetry=None)
    assert _sum_subtree_tokens_and_cost(pool, _FakeInst('root')) == (0, 0.0)


def test_run_child_core_includes_subagent_tokens(monkeypatch):
    """The completion message's token total is the child + every descendant, and
    elapsed is present — both surfaced through the real run_child_core path."""
    child = _FakeInst('code_worker', children=['sub1'])
    sub1 = _FakeInst('sub1', children=['sub2'])
    sub2 = _FakeInst('sub2', children=[])
    # Fresh instance: the run itself generates the subtree total (mutates the
    # accumulator inside _create_and_run_agent), so the per-call delta (BUG_0326)
    # equals the full child + descendants sum.
    gen = {'code_worker': 0, 'sub1': 0, 'sub2': 0}
    pool = _FakePool(
        {'code_worker': child, 'sub1': sub1, 'sub2': sub2},
        _FakeTelemetry(generated=gen),
    )
    engine = _MutatingEngine(
        child, [{'role': 'assistant', 'content': 'done'}],
        lambda: gen.update({'code_worker': 1000, 'sub1': 2190, 'sub2': 0}),
    )
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'done')

    out = run_child_core(engine, pool, 'coder', 'code_worker', {}, 'Main', 1)

    assert out.startswith("[Agent 'code_worker' Completed in ")
    # 1000 + 2190 + 0 (sub2) = 3190 generated, thousands-separated.
    # BUG_0521: subtree total now labeled (incl. sub-agents).
    assert re.search(r'Completed in (\d+s|\d+m \d+s), generated: 3,190 tok \(incl\. sub-agents\)\]:\ndone$', out), out


def test_call_agent_generated_is_per_call_delta(monkeypatch):
    """BUG_0326: a REUSED instance's completion tag reports only this call's
    increment (post-run total - pre-run baseline), not the lifetime accumulator."""
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'done')

    # Reused instance: telemetry already holds a prior lifetime total of 4000.
    gen = {'worker1': 4000}
    inst = _FakeInst('worker1')
    pool = _FakePool({'worker1': inst}, _FakeTelemetry(generated=gen))
    # The run generates 500 more -> lifetime total becomes 4500.
    engine = _MutatingEngine(inst, [{'role': 'assistant', 'content': 'done'}],
                             lambda: gen.__setitem__('worker1', 4500))

    out = run_child_core(engine, pool, 'coder', 'worker1', {}, 'parent', 1)

    assert out.startswith("[Agent 'worker1' Completed in ")
    # The per-call DELTA (4500 - 4000 = 500), NOT the lifetime total (4,500).
    assert re.search(r'Completed in (\d+s|\d+m \d+s), generated: 500 tok\]:\ndone$', out), out
    assert '4,500' not in out

    # Fresh instance: no prior accumulator entry -> baseline 0 -> reports its full total.
    gen_fresh = {}
    inst_fresh = _FakeInst('fresh1')
    pool_fresh = _FakePool({'fresh1': inst_fresh}, _FakeTelemetry(generated=gen_fresh))
    engine_fresh = _MutatingEngine(inst_fresh, [{'role': 'assistant', 'content': 'done'}],
                                   lambda: gen_fresh.__setitem__('fresh1', 700))

    out_fresh = run_child_core(engine_fresh, pool_fresh, 'coder', 'fresh1', {}, 'parent', 1)
    assert re.search(r'Completed in (\d+s|\d+m \d+s), generated: 700 tok\]:\ndone$', out_fresh), out_fresh


# ── Slice 4 — system_info Budget/Cost self-info ─────────────────────────────


class _SIInst:
    """Instance view for the system_info budget block."""

    def __init__(self, name, _current_turn, max_turns, token_budget, budget_unit='turns'):
        self.instance_name = name
        self._current_turn = _current_turn
        self.max_turns = max_turns
        self.token_budget = token_budget
        self.budget_unit = budget_unit


class _SIPool:
    """Pool mirror of test_system_info_server._FakePool, plus telemetry + instance."""

    def __init__(self, inst, telemetry):
        self.server_info = None
        self.instance_conversations = {}
        self.operation_manager = None
        self.telemetry = telemetry
        self._by_name = {inst.instance_name: inst}
        self._conv = []

    def get_instance(self, name):
        return self._by_name.get(name)

    def get_conversation(self, name):
        return list(self._conv)


def _slice4_call(inst, telemetry):
    tool = SystemInfo(agent_pool=_SIPool(inst, telemetry), agent_name=inst.instance_name)
    return tool.call('')


def test_system_info_budget_block_present_when_configured():
    inst = _SIInst('me', _current_turn=3, max_turns=50, token_budget=100000, budget_unit='tokens')
    # total >> generated: the block must read the completion-only view (the same
    # signal the tokens-mode budget uses), never the prompt-inclusive total.
    telem = _FakeTelemetry(totals={'me': 200000}, generated={'me': 42190}, cost={'me': 0.012345})
    out = _slice4_call(inst, telem)

    assert 'Budget / Cost:' in out
    assert 'generated: 42,190 tokens' in out
    assert 'consumed:' not in out
    assert 'budget: 100,000 tokens (budget_unit=tokens)' in out
    assert 'remaining: 57,810 tokens' in out
    assert 'cost: $0.012345' in out


def test_system_info_budget_block_priced_only_no_remaining():
    inst = _SIInst('me', _current_turn=2, max_turns=50, token_budget=0)
    telem = _FakeTelemetry(totals={'me': 5000}, generated={'me': 700}, cost={'me': 0.001})
    out = _slice4_call(inst, telem)

    assert 'Budget / Cost:' in out
    assert 'generated: 700 tokens' in out
    assert 'cost: $0.001' in out
    # No token budget -> no budget/remaining lines.
    assert 'budget:' not in out
    assert 'remaining:' not in out


def test_system_info_budget_block_absent_when_unconfigured():
    # token_budget 0 + unpriced (cost None) -> whole block absent, but the tool still runs.
    inst = _SIInst('me', _current_turn=1, max_turns=50, token_budget=0, budget_unit='turns')
    telem = _FakeTelemetry(totals={'me': 500}, cost=None)
    out = _slice4_call(inst, telem)

    assert 'Budget / Cost:' not in out
    # Sibling line still present -> proves we're in the right region and the block is
    # gated, not that the run crashed into a different code path.
    assert 'Current Turn:' in out
