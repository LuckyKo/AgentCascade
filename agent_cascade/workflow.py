"""Declarative workflow graphs with conditional edges (LangGraph-inspired).

Nodes = agent invocations (each reads/writes a shared state dict).
Edges = deterministic routing based on state (NOT LLM-decided).

The :meth:`WorkflowGraph.run` loop is pure Python: LLM calls happen *inside*
node functions (e.g. via ``call_agent``), never in the routing decision, so the
control flow is fully deterministic and reproducible.
"""

from collections.abc import Callable

State = dict
NodeFn = Callable[[State], State]
Router = Callable[[State], str]

DEFAULT_MAX_ITERATIONS = 100  # cap on node executions before the graph is deemed stuck


class WorkflowError(Exception):
    """Base exception for workflow graph errors."""


class WorkflowLoopError(WorkflowError):
    """Raised when ``run`` exceeds ``max_iterations`` without terminating.

    Indicates a cycle whose routing never reaches a node with no outgoing edge —
    the graph as configured cannot finish on its own.
    """


class WorkflowGraph:
    """A deterministic directed graph of state-transforming nodes.

    Nodes are registered with the :meth:`node` decorator and receive the shared
    state dict, returning it (possibly mutated). Routing is decided by static
    edges or by per-node predicate functions; when a node has both, the
    conditional edge wins. Execution starts at the entry node and ends when the
    current node has no outgoing edge.

    Args:
        name: Human-readable name for this workflow.
        entry: Optional name of the entry node. When omitted, the first node
            registered via :meth:`node` becomes the entry point.
    """

    def __init__(self, name: str, entry: str | None = None):
        self.name = name
        self._nodes: dict[str, NodeFn] = {}
        self._edges: dict[str, str] = {}  # static edges: node -> next
        self._conditional_edges: dict[str, Router] = {}  # node -> predicate
        self._entry = entry

    def node(self, name: str):
        """Decorator: register a node function. Returns the function unchanged."""
        def decorator(fn: NodeFn) -> NodeFn:
            self._nodes[name] = fn
            return fn
        return decorator

    def add_edge(self, from_node: str, to_node: str):
        """Add a static edge: after ``from_node``, go to ``to_node``."""
        self._edges[from_node] = to_node

    def add_conditional_edge(self, from_node: str, predicate: Router):
        """Add a conditional edge: after ``from_node``, call ``predicate(state)``
        to obtain the next node name."""
        self._conditional_edges[from_node] = predicate

    def _resolve_next(self, current: str, state: State) -> str | None:
        """Return the next node after ``current``, or None to stop.

        A conditional edge always wins over a static edge on the same node.
        """
        router = self._conditional_edges.get(current)
        if router is not None:
            return router(state)
        return self._edges.get(current)

    def run(self, initial_state: State, max_iterations: int = DEFAULT_MAX_ITERATIONS) -> State:
        """Execute the workflow graph deterministically.

        ``initial_state`` is shallow-copied so the caller's top-level dict is
        never mutated; each node receives and returns the (possibly mutated)
        working state. Only top-level keys are isolated — nested mutable values
        are shared, so nodes must not mutate them in place if the caller's state
        must survive.

        Routing after each node: a conditional edge (if registered on the node)
        wins over a static edge. If neither is registered — or a conditional
        router returns ``None`` — the graph terminates and the state is returned.

        Args:
            initial_state: Starting state for the workflow.
            max_iterations: Upper bound on node executions before the graph is
                considered stuck in an un-terminating cycle.

        Returns:
            The final state after reaching a node with no outgoing edge.

        Raises:
            WorkflowError: No nodes registered, the entry node is not registered,
                or an edge routes to a node that was never registered.
            WorkflowLoopError: ``max_iterations`` node executions occurred without
                the graph terminating.
        """
        entry = self._entry
        if entry is None:
            if not self._nodes:
                raise WorkflowError(f"Workflow '{self.name}' has no nodes to run")
            entry = next(iter(self._nodes))  # first-registered node
        if entry not in self._nodes:
            raise WorkflowError(
                f"Entry node '{entry}' is not registered in workflow '{self.name}'"
            )

        state = dict(initial_state)
        current = entry
        last_run = entry
        for _ in range(max_iterations):
            if current not in self._nodes:
                raise WorkflowError(
                    f"Edge routes to unknown node '{current}' in workflow '{self.name}'"
                )
            state = self._nodes[current](state)
            last_run = current
            nxt = self._resolve_next(current, state)
            if nxt is None:
                return state
            current = nxt

        raise WorkflowLoopError(
            f"Workflow '{self.name}' exceeded {max_iterations} iterations; "
            f"last executed node '{last_run}' never reached a terminating edge"
        )
