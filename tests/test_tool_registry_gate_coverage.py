"""BUG_0411 — registry invariant: every OFFERED tool is gate-covered.

The dispatch gate (``ToolDispatcher._validate_tool_args``) runs for every generic tool
that flows through the standard ``execute_tool`` else-branch. Four sub-agent/context
tools are handled by dedicated branches BEFORE that else-branch and never reach the
gate by design. Anything else in ``AVAILABLE_TOOLS`` must therefore be reachable by
the gate: registered in ``TOOL_REGISTRY`` (so ``template.function_map`` resolves it)
with a non-empty schema, OR declare ``arg_gate != 'enforce'`` (an explicit, reviewed
opt-out) — otherwise a future tool added to the prompt without a schema would be
dispatched unvalidated and run with silently-wrong defaults.

This catches the real regression: a new tool advertised in ``AVAILABLE_TOOLS`` that
ships with no registered class / empty schema and no declared ``arg_gate`` opt-out
would be dispatched unvalidated and run with silently-wrong defaults. The four
``GATE_BYPASS`` tools are listed by hand — they are handled by dedicated branches that
run before the generic else-branch (each doing its own argument validation), so they
are subtracted from the coverage check rather than asserted against a literal.
"""
import pytest

import agent_cascade.agent_factory  # noqa: F401  registers most custom tools
# Lazily-registered tools import their class on module import; force them in.
import agent_cascade.tools.custom.send_message  # noqa: F401
import agent_cascade.tools.search_tools.tool_search  # noqa: F401
import agent_cascade.tools.media_gen  # noqa: F401
from agent_cascade.prompts.dna import AVAILABLE_TOOLS
from agent_cascade.tools import TOOL_REGISTRY

# Tools handled by dedicated branches BEFORE the generic else-branch, so they
# legitimately bypass _validate_tool_args (they have their own arg validation in
# _validate_call_agent_args / proxy schema / compression handler).
GATE_BYPASS = {
    'call_agent',
    'call_cli_agent',
    'dismiss_agent',
    'compress_context',
}


@pytest.mark.parametrize('tool_name', sorted(set(AVAILABLE_TOOLS) - GATE_BYPASS))
def test_offered_generic_tool_is_gate_covered(tool_name):
    cls = TOOL_REGISTRY.get(tool_name)
    assert cls is not None, (
        f'{tool_name} is offered in AVAILABLE_TOOLS but not registered in TOOL_REGISTRY — '
        'it cannot be gated and would crash _call_tool on dispatch.'
    )
    gate = getattr(cls, 'arg_gate', 'enforce')
    params = getattr(cls, 'parameters', None)
    has_schema = isinstance(params, (dict, list)) and bool(params)
    # Either the gate can validate it (schema present), or it opted out explicitly.
    assert has_schema or gate != 'enforce', (
        f'{tool_name} is offered but has an empty schema and arg_gate={gate!r}: '
        'add a schema so the dispatch gate can validate it, or declare '
        "arg_gate='lenient'/'skip' with a comment explaining why validation is deferred."
    )
