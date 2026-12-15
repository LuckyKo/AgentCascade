"""BUG_0590 — regression tests for the completion-tag generated-token floor.

Mechanism (see reports/bug0590-mechanism.md): the per-call ``generated:`` number
was ``max(0, after_generated - baseline_generated)`` over a subtree lifetime-sum
walk. The subtree baseline is captured BEFORE the instance-reuse path clears the
child's ``_child_instances`` tree, so a shrinking tree makes ``after < baseline``
and clamps a report-producing child to 0 even though it emitted real output.

Fix: ``_completion_generated_tokens`` floors the subtree delta with the child's
OWN per-run generated-token delta (its lifetime accumulator is monotonic — the
only in-process popper has no production caller), so a shrink can never drive
the number below the child's own output. The intact-tree "incl. sub-agents"
case is unchanged (subtree delta >= own delta).

Tests use a REAL TelemetryCollector (not a bare MagicMock pool), driven through
the real ``run_child_core`` path, per the cost_slice2 accumulator lesson.

Run: python -m pytest -o addopts="" -p no:cacheprovider tests/test_bug0590_completion_token_floor.py -v
"""

import re
import sys

import pytest

sys.path.insert(0, __import__('os').path.join(__import__('os').path.dirname(__file__), '..'))

from agent_cascade import child_runner as child_runner_mod
from agent_cascade.child_runner import _completion_generated_tokens, run_child_core
from agent_cascade.telemetry import TelemetryCollector


# ── Explicit fakes (no MagicMock auto-attr) ──────────────────────────────────


class _Inst:
    """Stands in for AgentInstance: only the fields the token-walk / tag read."""

    def __init__(self, name, children=None):
        self.instance_name = name
        self._child_instances = list(children or [])
        self.is_terminated = False
        self.trace_id = ''


class _Pool:
    """Minimal pool: token-walk (get_instance + telemetry) + _check_status attrs."""

    def __init__(self, by_name, telemetry):
        self._by_name = dict(by_name)
        self.telemetry = telemetry
        self.stopped = False
        self.terminated_instances = set()
        self._halted_instances = set()
        self._compression_halted = set()

    def get_instance(self, name):
        return self._by_name.get(name)


class _RunEngine:
    """Engine stand-in that applies ``on_run`` inside ``_create_and_run_agent``,
    simulating everything the real run does to the accumulators / child tree
    (reuse ``.clear()`` + token accumulation + new in-run child) strictly AFTER
    the baseline capture and BEFORE the post-read."""

    def __init__(self, inst, conv, on_run):
        self._inst = inst
        self._conv = conv
        self._on_run = on_run

    def _create_and_run_agent(self, *args, **kwargs):
        self._on_run()
        return self._inst, self._conv


# ── Collector helpers ────────────────────────────────────────────────────────


def _new_collector(tmp_path) -> TelemetryCollector:
    """Real collector writing to an isolated tmp dir (never pollutes workspace)."""
    return TelemetryCollector(log_dir=str(tmp_path), instance_id='bug0590-test')


def _seed_generated(collector, name, tokens):
    """Drive the real LLM-call choke point so ``generated_tokens`` for ``name``
    accumulates by exactly ``tokens`` (unpriced call -> completion-only view,
    matching _sum_subtree_tokens_and_cost's read)."""
    collector.record_llm_call_start(name, input_tokens_est=0)
    collector.record_llm_call_end(name, output_tokens_est=tokens)


def _completion_record(collector):
    """The last in-memory ``call_agent_completion`` event (no extra mocking)."""
    for ev in reversed(list(collector.events)):
        if ev.get('type') == 'call_agent_completion':
            return ev
    return None


# ── Pure helper: unit-test the floored arithmetic directly ────────────────────


def test_pure_helper_shrink_floors_to_own_delta():
    # Live incident shape: subtree shrank (44,620 < 71,635) but own delta 20,738.
    result = _completion_generated_tokens(44620, 71635, 25408, 4670)
    assert result == 20738, result
    # Without the floor this would be 0.
    assert max(0, 44620 - 71635) == 0


def test_pure_helper_intact_tree_uses_subtree_delta():
    # subtree delta >= own delta -> floor never binds, result == subtree delta.
    result = _completion_generated_tokens(5000, 3000, 1500, 1000)
    assert result == 2000  # subtree_delta 2000 > own_delta 500


def test_pure_helper_fresh_instance_both_positive():
    # Fresh instance: baseline 0, post = own == subtree (leaf).
    assert _completion_generated_tokens(700, 0, 700, 0) == 700


def test_pure_helper_telemetry_absent_equals_bare_subtree_delta():
    # own values 0 (no telemetry) -> floor 0 -> byte-identical to old max(0,...).
    assert _completion_generated_tokens(3000, 1000, 0, 0) == 2000
    assert _completion_generated_tokens(500, 1000, 0, 0) == 0  # negative subtree still 0


def test_pure_helper_zero_everywhere():
    assert _completion_generated_tokens(0, 0, 0, 0) == 0


# ── Integration: the real run_child_core path ─────────────────────────────────


def test_shrink_case_floors_to_own_run_delta(monkeypatch, tmp_path):
    """The bug: a reused child whose tree shrinks mid-run must NOT report 0.

    Seeds video-dig (own 4,670) -> ninfer (38,288) -> encv (28,677); subtree
    baseline = 71,635, own_baseline = 4,670. The "run" clears the child tree
    (reuse), adds 20,738 to video-dig's own accumulator (-> 25,408) and adds a
    new in-run child plan-review (19,212); subtree post-read = 44,620. The bare
    subtree delta would be 0; the floor lifts it to the child's own 20,738.
    """
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'done')

    collector = _new_collector(tmp_path)
    for name, tok in (('video-dig', 4670), ('ninfer', 38288), ('encv', 28677)):
        _seed_generated(collector, name, tok)

    video = _Inst('video-dig', children=['ninfer'])
    ninfer = _Inst('ninfer', children=['encv'])
    encv = _Inst('encv')
    pool = _Pool({'video-dig': video, 'ninfer': ninfer, 'encv': encv}, collector)

    def on_run():
        # 1) simulate the instance-reuse .clear() of the child tree
        video._child_instances.clear()
        # 2) the run itself produces 20,738 more on video-dig's own accumulator
        _seed_generated(collector, 'video-dig', 20738)
        # 3) a new in-run descendant appears: plan-review (19,212)
        _seed_generated(collector, 'plan-review', 19212)
        video._child_instances.append('plan-review')
        pool._by_name['plan-review'] = _Inst('plan-review')

    out = run_child_core(_RunEngine(video, [{'role': 'assistant', 'content': 'done'}], on_run),
                         pool, 'researcher', 'video-dig', {}, 'MainDev', 1)

    # NON-ZERO and floored to the child's own run delta (20,738), NOT 0.
    assert re.search(r'generated: 20,738 tok \(incl\. sub-agents\)\]:\ndone$', out), out
    assert 'generated: 0 tok' not in out
    # The floored number must also reach the structured completion record.
    rec = _completion_record(collector)
    assert rec is not None
    assert rec['generated_tokens'] == 20738
    assert rec['instance'] == 'video-dig'


def test_no_shrink_case_uses_subtree_delta(monkeypatch, tmp_path):
    """Intact tree: the result equals the subtree delta, no floor, no inflation."""
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'done')

    collector = _new_collector(tmp_path)
    for name, tok in (('root', 1000), ('a', 1000), ('b', 1000)):
        _seed_generated(collector, name, tok)

    root = _Inst('root', children=['a', 'b'])
    pool = _Pool({'root': root, 'a': _Inst('a'), 'b': _Inst('b')}, collector)
    # baseline subtree = 3000, own_baseline = 1000

    def on_run():
        # All three grow; tree never shrinks. subtree post = 5000 -> delta 2000.
        _seed_generated(collector, 'root', 500)   # own delta 500
        _seed_generated(collector, 'a', 500)
        _seed_generated(collector, 'b', 1000)

    out = run_child_core(_RunEngine(root, [{'role': 'assistant', 'content': 'done'}], on_run),
                         pool, 'coder', 'root', {}, 'parent', 1)

    assert re.search(r'generated: 2,000 tok \(incl\. sub-agents\)\]:\ndone$', out), out
    # Confirms floor did not bind: subtree_delta(2000) > own_delta(500).
    rec = _completion_record(collector)
    assert rec['generated_tokens'] == 2000


def test_unpriced_subtree_cost_is_zero(monkeypatch, tmp_path):
    """All-unpriced subtree -> completion tag carries no cost segment (unchanged)."""
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'done')

    collector = _new_collector(tmp_path)
    leaf = _Inst('leaf')
    pool = _Pool({'leaf': leaf}, collector)

    # Generate 500 DURING the run (baseline 0 -> post 500 -> per-call delta 500).
    out = run_child_core(
        _RunEngine(leaf, [{'role': 'assistant', 'content': 'done'}],
                   lambda: _seed_generated(collector, 'leaf', 500)),
        pool, 'coder', 'leaf', {}, 'parent', 1)

    assert re.search(r'generated: 500 tok\]:\ndone$', out), out
    assert 'cost:' not in out
    # Leaf (no children) -> no (incl. sub-agents) qualifier.
    assert '(incl. sub-agents)' not in out
    rec = _completion_record(collector)
    assert rec['cost'] == 0.0


def test_telemetry_absent_is_byte_identical_subtree_delta(monkeypatch):
    """_telem is None -> own_baseline/after_own are 0 -> floor 0 -> result equals
    the bare subtree delta (regression guard for the no-telemetry path)."""
    monkeypatch.setattr(child_runner_mod, 'extract_instance_output', lambda *a, **k: 'done')

    # Stub the subtree read to a known baseline(1000) -> post(3000) so the bare
    # subtree delta (2000) is non-trivial while telemetry stays absent on the pool.
    reads = iter([(1000, 0.0), (3000, 0.0)])
    monkeypatch.setattr(child_runner_mod, '_sum_subtree_tokens_and_cost',
                        lambda pool, inst: next(reads))

    inst = _Inst('no-telem')
    pool = _Pool({'no-telem': inst}, telemetry=None)

    out = run_child_core(
        _RunEngine(inst, [{'role': 'assistant', 'content': 'done'}], lambda: None),
        pool, 'coder', 'no-telem', {}, 'parent', 1)

    # max(0, 3000-1000) = 2000, floor (0) does not change it.
    assert re.search(r'generated: 2,000 tok\]:\ndone$', out), out
