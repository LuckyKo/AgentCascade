"""BUG_0411 S1 — tool-argument dispatch gate unit tests.

The single dispatch gate (``ToolDispatcher._validate_tool_args``) validates a tool
call's arguments against the tool's schema BEFORE any side effect happens, so a
malformed call is rejected with a self-diagnosing ``ToolArgumentValidationError``
instead of running with silently-wrong defaults or crashing mid-execution.

Most tests exercise the gate directly on a spy tool (and a couple of real tools)
rather than driving the whole ``execute_tool`` path — the gate is the unit under test
and is side-effect-free by construction (it only calls ``validate_args``, never
``call()``), so a spy whose ``call()`` flips a flag proves "no side effect before
the gate decides." One integration test (``test_execute_tool_gates_raw_string_when_resolution_fails``)
drives the real ``execute_tool`` to pin the raw-string-vs-resolved selection and the
gate-before-generic-error ordering.
"""
import jsonschema
import pytest

from agent_cascade import settings
from agent_cascade.exceptions import ToolArgumentValidationError
from agent_cascade.tool_dispatcher import ToolDispatcher
from agent_cascade.tools.base import BaseTool, register_tool
from agent_cascade.tools.image_gen import ImageGen


def _dispatcher():
    """A ToolDispatcher bare instance: ``_validate_tool_args`` uses only local
    imports + the module logger, never ``self.pool``/``self.engine``, so we can
    construct without the (heavy) pool/engine wiring the real __init__ needs."""
    return object.__new__(ToolDispatcher)


@register_tool('_gate_spy', allow_overwrite=True)
class _Spy(BaseTool):
    """Strict schema; ``call()`` records that it was invoked. The gate must reject
    before this flag ever flips."""
    name = '_gate_spy'
    description = 'gate spy'
    parameters = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {'a': {'type': 'string'}, 'b': {'type': 'integer'}},
        'required': ['a'],
    }
    called = False

    def call(self, params, **kwargs):
        _Spy.called = True
        return 'CALLED'


@pytest.fixture(autouse=True)
def _no_offswitch():
    """Pin the kill-switch ON for the reject tests, and reset the spy flag each case."""
    settings.TOOL_ARG_VALIDATION_ENFORCED = True
    settings.TOOL_ARG_VALIDATION_MCP = True
    _Spy.called = False
    yield
    settings.TOOL_ARG_VALIDATION_ENFORCED = True
    settings.TOOL_ARG_VALIDATION_MCP = True


def test_rejects_unknown_param_before_any_side_effect():
    with pytest.raises(ToolArgumentValidationError) as ei:
        _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', {'a': 'x', 'bogus': 1})
    assert ei.value.reason == 'unknown_parameter'
    assert ei.value.tool_name == '_gate_spy'
    assert 'bogus' in str(ei.value)
    assert _Spy.called is False  # call() must never run on a rejected call


def test_rejects_missing_required():
    with pytest.raises(ToolArgumentValidationError) as ei:
        _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', {'b': 1})
    assert ei.value.reason == 'missing_required'
    assert 'a' in str(ei.value)
    assert _Spy.called is False


def test_rejects_type_mismatch():
    with pytest.raises(ToolArgumentValidationError) as ei:
        _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', {'a': 5})
    assert ei.value.reason == 'type_mismatch'
    assert _Spy.called is False


def test_reject_message_is_engine_renderable_as_error_prefix():
    """The engine's dedicated except-clause renders f'ERROR: {e}' and marks the call
    failed; pin that the gate's message keeps that shape (no crash dump) and carries
    the machine-readable reason for telemetry (_tool_error)."""
    with pytest.raises(ToolArgumentValidationError) as ei:
        _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', {'a': 'x', 'bogus': 1})
    rendered = f'ERROR: {ei.value}'
    assert rendered.startswith('ERROR:')
    assert 'bogus' in rendered
    assert ei.value.reason == 'unknown_parameter'  # what tool_execution stores in _tool_error


def test_canonical_call_passes_gate_without_invoking_call():
    d = _dispatcher()
    assert d._validate_tool_args(_Spy(), '_gate_spy', {'a': 'x'}) is None
    assert _Spy.called is False  # the gate validates only; it never calls the tool


def test_offswitch_is_a_noop_passthrough(monkeypatch):
    """TOOL_ARG_VALIDATION_ENFORCED=0 (settings.TOOL_ARG_VALIDATION_ENFORCED False)
    must make the gate a pass-through: a clearly-invalid call must NOT raise."""
    monkeypatch.setattr(settings, 'TOOL_ARG_VALIDATION_ENFORCED', False)
    # Garbage that would otherwise be rejected loudly — must sail through untouched.
    assert _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', {'bogus': 'anything'}) is None
    assert _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', {}) is None


def test_broken_schema_is_logged_and_skipped_not_raised(caplog):
    """A tool whose own schema is invalid (jsonschema.SchemaError) is the tool's bug,
    not the caller's — the gate logs a warning and lets the call proceed rather than
    rejecting the caller."""
    @register_tool('_gate_bad_schema', allow_overwrite=True)
    class _Bad(BaseTool):
        name = '_gate_bad_schema'
        description = 'broken schema'
        parameters = {'type': 'object', 'properties': {'x': {'type': 'NOT_A_TYPE'}}}

        def call(self, params, **kwargs):
            return 'X'

    d = _dispatcher()
    # Would raise SchemaError directly...
    with pytest.raises(jsonschema.SchemaError):
        _Bad().validate_args({'x': '1'})
    # ...but the gate skips it and returns None.
    result = d._validate_tool_args(_Bad(), '_gate_bad_schema', {'x': '1'})
    assert result is None
    assert any('_gate_bad_schema' in r.message and 'skipping gate' in r.message for r in caplog.records)


def test_arg_gate_skip_opts_out(monkeypatch):
    """A tool declaring ``arg_gate='skip'`` is never validated by the gate."""
    @register_tool('_gate_skip', allow_overwrite=True)
    class _Skip(BaseTool):
        name = '_gate_skip'
        arg_gate = 'skip'
        description = 'skip'
        parameters = {'type': 'object', 'additionalProperties': False,
                      'properties': {'a': {'type': 'string'}}, 'required': ['a']}

        def call(self, params, **kwargs):
            return 'X'

    # 'bogus' would be rejected by the strict schema, but skip bypasses the gate.
    assert _dispatcher()._validate_tool_args(_Skip(), '_gate_skip', {'bogus': 1}) is None


def test_arg_gate_lenient_logs_but_does_not_raise(caplog):
    """``arg_gate='lenient'`` (advisory-only schema tools whose runtime guard is the
    authority) logs a rejection but returns None instead of blocking."""
    @register_tool('_gate_lenient', allow_overwrite=True)
    class _L(BaseTool):
        name = '_gate_lenient'
        arg_gate = 'lenient'
        description = 'lenient'
        parameters = {'type': 'object', 'additionalProperties': False,
                      'properties': {'a': {'type': 'string'}}, 'required': ['a']}

        def call(self, params, **kwargs):
            return 'X'

    with caplog.at_level('WARNING'):
        result = _dispatcher()._validate_tool_args(_L(), '_gate_lenient', {'bogus': 1})
    assert result is None  # logged only, not raised
    assert any('_gate_lenient' in r.message and 'lenient' in r.message for r in caplog.records)


def test_mcp_stub_empty_props_passes_gate(monkeypatch):
    """An MCP stub with an empty-properties schema accepts any args (jsonschema
    vacuously true), so the gate does not block it."""
    @register_tool('_gate_mcp_stub', allow_overwrite=True)
    class _M(BaseTool):
        name = '_gate_mcp_stub'
        description = 'mcp stub'
        parameters = {'type': 'object', 'properties': {}}

        def call(self, params, **kwargs):
            return 'X'

    assert _dispatcher()._validate_tool_args(_M(), '_gate_mcp_stub', {'anything': 'goes'}) is None


def test_mcp_killswitch_skips_mcp_tools(monkeypatch):
    """TOOL_ARG_VALIDATION_MCP=0 skips gating for tools flagged as MCP."""
    from agent_cascade.tools.mcp_manager import MCPManager

    @register_tool('_gate_mcp_rejected', allow_overwrite=True)
    class _R(BaseTool):
        name = '_gate_mcp_rejected'
        description = 'mcp tool that would reject'
        parameters = {'type': 'object', 'additionalProperties': False,
                      'properties': {'a': {'type': 'string'}}, 'required': ['a']}

        def call(self, params, **kwargs):
            return 'X'

    monkeypatch.setattr(MCPManager, 'is_mcp_tool', classmethod(lambda cls, tool_name: tool_name == '_gate_mcp_rejected'))
    # With MCP gating ON, the unknown param is rejected.
    settings.TOOL_ARG_VALIDATION_MCP = True
    with pytest.raises(ToolArgumentValidationError):
        _dispatcher()._validate_tool_args(_R(), '_gate_mcp_rejected', {'bad': 1})
    # With MCP gating OFF, the same call is skipped (no raise).
    monkeypatch.setattr(settings, 'TOOL_ARG_VALIDATION_MCP', False)
    assert _dispatcher()._validate_tool_args(_R(), '_gate_mcp_rejected', {'bad': 1}) is None


def test_multimodal_tool_unaffected_by_gate():
    """A multimodal-producing tool (image_gen) validates fine through the gate — the
    gate touches arguments only, never the (list/ContentItem) return value."""
    d = _dispatcher()
    assert d._validate_tool_args(ImageGen(), 'image_gen', {'prompt': 'a cat'}) is None


def test_raw_args_parse_failure_yields_truncation_message_not_generic():
    """When placeholder resolution fails, the dispatcher gates the RAW string; the
    brace-balance precheck must surface the self-diagnosing truncation message
    (reason='truncated_json'), not the generic 'Invalid JSON arguments' fallback."""
    with pytest.raises(ToolArgumentValidationError) as ei:
        _dispatcher()._validate_tool_args(_Spy(), '_gate_spy', '{"a": "x"')  # unbalanced -> truncated
    assert ei.value.reason == 'truncated_json'
    assert 'truncated' in str(ei.value).lower()
    assert 'Invalid JSON arguments' not in str(ei.value)


# ── #1: the gate + call() validate twice per dispatch, so the validator must be
# compiled ONCE per instance and reused, not recompiled every call. ──
def test_validator_compiled_once_and_reused_per_instance(monkeypatch):
    """BUG_0411 polish. jsonschema.validate rebuilds+recompiles its validator on every
    call; after the dispatch gate, validation now runs twice per dispatch. The fix caches
    one compiled validator per instance and reuses it. Assert the caching directly: a
    build caches on the instance, every later call reuses the SAME object with NO further
    validator_for call, and a fresh instance gets its own (the cache lives on the
    instance, not the shared class schema)."""
    import jsonschema.validators as jv

    tool = _Spy()
    calls = []
    real = jv.validator_for

    def spy(schema, *a, **k):
        calls.append(schema)
        return real(schema, *a, **k)

    monkeypatch.setattr(jv, 'validator_for', spy)

    first = tool._get_validator()
    assert first is tool._validator, 'first build must cache the validator on the instance'
    after_build = len(calls)  # one build may hit validator_for more than once (check_schema)
    assert tool._get_validator() is first
    assert tool._get_validator() is first
    assert len(calls) == after_build, 'a cached validator must NOT recompile on reuse'

    # A fresh instance must compile its own (cache is per-instance, not shared on the class)
    assert _Spy()._get_validator() is not first, 'fresh instance must not share the cached validator'


# ── #4: execute_tool integration — bare dispatcher + stub template (same harness idea
# as tests/test_holder_dms.py's dispatch-boundary tests). Drives the REAL execute_tool so
# the resolved-is-None RAW-string ordering is pinned, not just _validate_tool_args in isolation. ──
class _GatePool:
    """Minimal pool double: execute_tool's generic branch only needs get_template."""
    def __init__(self, template):
        self._template = template

    def get_template(self, agent_class):
        return self._template

    def get_instance(self, name):
        return None

    def _mark_activity(self, name):
        pass


class _GateEngine:
    """Engine double whose placeholder resolution FAILS (returns None), so execute_tool
    takes the resolved-is-None branch and must gate the RAW tool_args string."""
    def _resolve_placeholders(self, tool_args, instance_name, tool_name):
        return None

    def _cache_tool_args(self, *args, **kwargs):
        pass


class _GateTemplate:
    def __init__(self, function_map):
        self.function_map = function_map

    def _call_tool(self, tool_name, tool_args, **kwargs):
        _Spy.called = True  # must never run: the gate raises before this is reached
        return 'CALLED'


class _GateInst:
    """Minimal instance double — execute_tool reads only these attributes on the generic path."""
    agent_class = 'coder'
    instance_name = 'gate_inst'
    _in_blocking_tool = None
    last_activity = 0.0


def _execute_tool_dispatcher(tool_obj):
    from agent_cascade.tool_dispatcher import ToolDispatcher
    template = _GateTemplate({'_gate_spy': tool_obj})
    d = ToolDispatcher(_GatePool(template))
    d.set_engine(_GateEngine())
    return d


def test_execute_tool_gates_raw_string_when_resolution_fails(monkeypatch):
    """Drive the REAL execute_tool with a RAW truncated JSON string and a resolver that
    fails (resolved is None). The dispatcher must gate the RAW tool_args BEFORE returning
    the generic 'Invalid JSON arguments' fallback, surfacing the truncation message. This
    pins BOTH the raw-string selection (gating `resolved`=None would yield type_mismatch,
    not truncated_json) AND the gate-before-generic ordering (a wrong order returns the
    generic string WITHOUT raising, so pytest.raises would not fire)."""
    from agent_cascade import settings as ac_settings
    monkeypatch.setattr(ac_settings, 'MCP_LAZY_CONNECT', False)  # lazy-MCP preflight is a no-op for non-MCP tools
    d = _execute_tool_dispatcher(_Spy())
    with pytest.raises(ToolArgumentValidationError) as ei:
        d.execute_tool(_GateInst(), '_gate_spy', '{"a": "x"', [])
    assert ei.value.reason == 'truncated_json'
    assert 'truncated' in str(ei.value).lower()
    assert 'Invalid JSON arguments' not in str(ei.value)
    assert _Spy.called is False
