"""Tests for the declarative workflow graph (agent_cascade.workflow).

Covers the seven behaviors in the feature spec:
1. Linear multi-node flow with state propagation
2. Conditional branching (NEEDS WORK -> implement / PASS -> done)
3. Loop safety -> WorkflowLoopError at max_iterations
4. Entry node resolution (first-registered vs explicit ``entry=``)
5. No-edge termination
6. State isolation (run copies the input dict)
7. Conditional edge wins over static edge on the same node

All tests are self-contained — no LLM or API server required.
"""

import pytest

from agent_cascade.workflow import WorkflowError, WorkflowGraph, WorkflowLoopError


# ──────────────────────────────────────────────
# Helpers — node factories that record visit order
# ──────────────────────────────────────────────
def _recording(name):
    """Return a node fn that appends ``name`` to a 'visited' list in state."""
    def node(state):
        state.setdefault('visited', []).append(name)
        return state
    return node


# 1. Linear flow: research -> implement -> verify
def test_linear_flow_propagates_state():
    wf = WorkflowGraph('linear')

    @wf.node('research')
    def research(state):
        state['findings'] = 'some findings'
        return state

    @wf.node('implement')
    def implement(state):
        assert state['findings'] == 'some findings'  # reads prior node's output
        state['patch'] = 'a patch'
        return state

    @wf.node('verify')
    def verify(state):
        state['verdict'] = 'PASS'
        return state

    wf.add_edge('research', 'implement')
    wf.add_edge('implement', 'verify')  # verify has no outgoing edge -> done

    result = wf.run({})
    assert result['findings'] == 'some findings'
    assert result['patch'] == 'a patch'
    assert result['verdict'] == 'PASS'


# 2. Conditional branch routing both ways
def test_conditional_branch_retries_then_completes():
    wf = WorkflowGraph('fix-and-verify')

    @wf.node('implement')
    def implement(state):
        state['rounds'] = state.get('rounds', 0) + 1
        return state

    @wf.node('verify')
    def verify(state):
        # First pass needs work, second pass passes.
        state['verdict'] = 'PASS' if state['rounds'] >= 2 else 'NEEDS WORK'
        return state

    @wf.node('done')
    def done(state):
        state['finished'] = True
        return state

    wf.add_edge('implement', 'verify')
    wf.add_conditional_edge(
        'verify', lambda s: 'implement' if s['verdict'] == 'NEEDS WORK' else 'done'
    )

    result = wf.run({})
    assert result['verdict'] == 'PASS'
    assert result['finished'] is True
    assert result['rounds'] == 2  # retried implement exactly once


def test_conditional_branch_passes_first_try():
    # verify routes PASS->done, NEEDS WORK->implement; PASS on first try.
    wf = WorkflowGraph('pass-first')

    @wf.node('implement')
    def implement(state):
        state['rounds'] = state.get('rounds', 0) + 1
        state['verdict'] = 'PASS'
        return state

    @wf.node('verify')
    def verify(state):
        return state  # verdict already set

    @wf.node('done')
    def done(state):
        state['finished'] = True
        return state

    wf.add_edge('implement', 'verify')
    wf.add_conditional_edge(
        'verify', lambda s: 'implement' if s['verdict'] == 'NEEDS WORK' else 'done'
    )

    result = wf.run({})
    assert result['finished'] is True
    assert result['rounds'] == 1  # no retry when it passes first try


# 3. Loop safety
def test_loop_raises_at_max_iterations():
    wf = WorkflowGraph('self-loop')

    @wf.node('a')
    def a(state):
        state['count'] = state.get('count', 0) + 1
        return state

    # Always route back to self -> never terminates.
    wf.add_conditional_edge('a', lambda s: 'a')

    with pytest.raises(WorkflowLoopError):
        wf.run({}, max_iterations=5)


def test_loop_executes_exactly_max_iterations():
    # Isolated graph so the visit counter is unambiguous.
    visits = {'n': 0}
    wf = WorkflowGraph('counted-loop')
    wf.node('a')(lambda s: _bump(visits))
    wf.add_edge('a', 'a')

    with pytest.raises(WorkflowLoopError):
        wf.run({}, max_iterations=7)
    assert visits['n'] == 7


def _bump(counter):
    counter['n'] += 1
    return counter


# 4. Entry node resolution
def test_first_registered_is_default_entry():
    wf = WorkflowGraph('order-sensitive')
    wf.node('first')(_recording('first'))
    wf.node('second')(_recording('second'))
    wf.add_edge('first', 'second')
    result = wf.run({})
    assert result['visited'] == ['first', 'second']


def test_explicit_entry_overrides_registration_order():
    wf = WorkflowGraph('explicit-entry', entry='second')
    wf.node('first')(_recording('first'))
    wf.node('second')(_recording('second'))
    wf.node('third')(_recording('third'))
    wf.add_edge('second', 'third')
    result = wf.run({})
    assert result['visited'] == ['second', 'third']  # 'first' never runs


def test_unknown_entry_raises_workflow_error():
    wf = WorkflowGraph('bad-entry', entry='missing')
    wf.node('present')(_recording('present'))
    with pytest.raises(WorkflowError):
        wf.run({})


def test_no_nodes_raises_workflow_error():
    wf = WorkflowGraph('empty')
    with pytest.raises(WorkflowError):
        wf.run({})


def test_edge_to_unknown_node_raises_workflow_error():
    wf = WorkflowGraph('dangling')
    wf.node('a')(_recording('a'))
    wf.add_edge('a', 'ghost')  # 'ghost' was never registered
    with pytest.raises(WorkflowError):
        wf.run({})


# 5. No-edge termination
def test_stops_when_no_outgoing_edge():
    wf = WorkflowGraph('stop-node')
    wf.node('only')(_recording('only'))
    result = wf.run({})
    assert result['visited'] == ['only']  # ran once, then no edge -> done


# 6. State isolation
def test_run_does_not_mutate_input_dict():
    wf = WorkflowGraph('isolation')
    wf.node('a')(lambda s: s.update({'added': 1}) or s)

    original = {'keep': 1}
    result = wf.run(original)
    assert result == {'keep': 1, 'added': 1}
    assert original == {'keep': 1}  # caller's dict untouched
    assert result is not original


# 7. Conditional wins over static
def test_conditional_edge_wins_over_static():
    wf = WorkflowGraph('priority')
    wf.node('start')(_recording('start'))
    wf.node('static_target')(_recording('static_target'))
    wf.node('conditional_target')(_recording('conditional_target'))

    # Both edges on 'start': conditional must win.
    wf.add_edge('start', 'static_target')
    wf.add_conditional_edge('start', lambda s: 'conditional_target')

    result = wf.run({})
    assert result['visited'] == ['start', 'conditional_target']


# Docstring usage example (must work verbatim apart from imports).
def test_usage_example():
    wf = WorkflowGraph('fix-and-verify')

    @wf.node('research')
    def research(state):
        state['findings'] = 'some findings'
        return state

    @wf.node('implement')
    def implement(state):
        state['patch'] = 'a patch'
        return state

    @wf.node('verify')
    def verify(state):
        state['verdict'] = 'PASS'
        return state

    @wf.node('done')
    def done(state):
        return state

    wf.add_edge('research', 'implement')
    wf.add_edge('implement', 'verify')
    wf.add_conditional_edge('verify', lambda s: 'implement' if s['verdict'] == 'NEEDS WORK' else 'done')

    result = wf.run({'target': 'module_x'})
    assert result['verdict'] == 'PASS'
