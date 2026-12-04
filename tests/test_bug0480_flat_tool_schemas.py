"""BUG_0480: model-facing tool schemas must not carry a degenerate top-level anyOf/oneOf.

A top-level ``anyOf``/``oneOf`` whose branches ALL lack ``properties`` (required-only
branches), sitting as a sibling of ``type``+``properties``, makes Strata's schema->grammar
compiler (llama.cpp ``json-schema.cpp``) early-return on the anyOf and discard the sibling
``type``/``properties``/``required``. The branches then collapse to an unconstrained
"any JSON value" rule, so the argument grammar no longer FORCES any field and permits
``{}`` — which is exactly the empty-payload symptom BUG_0480 observed for ``propose_skill``
(and the latent co-risk for ``call_cli_agent``).

The fix flattens such schemas (the in-tool ``call()`` guard is authoritative; the
model-facing schema only needs to be a flat object schema that forces the fields). These
tests guard against reintroducing the degenerate shape.
"""
import jsonschema

# Trigger tool registration: the base tools + the custom tools (propose_skill, ...).
import agent_cascade.tools  # noqa: F401
import agent_cascade.tools.custom  # noqa: F401
from agent_cascade.tools.base import TOOL_REGISTRY


def _schema_for(cls):
    """Return the model-facing ``parameters`` schema for a tool class.

    Reads the class attribute when present (the common case); falls back to instantiating
    with an empty cfg for tools that build it in ``__init__``. Returns None if unavailable.
    """
    params = getattr(cls, 'parameters', None)
    if isinstance(params, dict):
        return params
    try:
        inst = cls({})
        return getattr(inst, 'parameters', None)
    except Exception:
        return None


def _has_degenerate_top_level_anyof(params):
    """True when ``params`` has a top-level anyOf/oneOf SIBLING of ``properties`` whose
    branches ALL lack ``properties`` — the exact shape that degenerates Strata's grammar."""
    if not isinstance(params, dict) or 'properties' not in params:
        return False
    for key in ('anyOf', 'oneOf'):
        branches = params.get(key)
        if not branches:
            continue
        if all(isinstance(b, dict) and 'properties' not in b for b in branches):
            return True
    return False


def test_no_degenerate_top_level_anyof_in_registered_tools():
    # Eagerly-registered tools (class/instance `parameters`).
    offenders = [name for name, cls in sorted(TOOL_REGISTRY.items())
                 if _has_degenerate_top_level_anyof(_schema_for(cls))]
    # Proxy-built tools (call_agent / call_cli_agent / dismiss_agent / ...) are NOT in
    # TOOL_REGISTRY — they build their schema from TOOL_METADATA via
    # _build_schema_from_metadata, so sweep that source of truth too.
    from agent_cascade.prompts.dna import TOOL_METADATA
    from agent_cascade.tools._agent_instance_proxy import _build_schema_from_metadata
    for name, entry in sorted(TOOL_METADATA.items()):
        params = _build_schema_from_metadata(name, entry).get('parameters')
        if _has_degenerate_top_level_anyof(params):
            offenders.append(name)
    assert not offenders, (
        f"Tools whose model-facing schema has a degenerate top-level anyOf/oneOf "
        f"(required-only branches, sibling of properties) that degenerates Strata's "
        f"argument grammar into unconstrained any-JSON: {offenders}. Flatten them "
        f"(BUG_0480) — the in-tool guard is authoritative, so the model-facing schema "
        f"must be a flat object schema that forces the fields."
    )


def test_propose_skill_schema_is_flat_and_field_forcing():
    from agent_cascade.tools.custom.propose_skill import ProposeSkill
    schema = ProposeSkill.parameters
    assert 'anyOf' not in schema and 'oneOf' not in schema, \
        'propose_skill must not carry a top-level anyOf/oneOf (BUG_0480)'
    assert schema.get('type') == 'object'
    assert 'name' in schema.get('properties', {})
    assert 'name' in schema.get('required', [])

    # Both valid call modes validate against the flat schema ...
    jsonschema.validate({'name': 'x', 'rating': 8}, schema)
    jsonschema.validate({'name': 'x', 'skill_content': 'c', 'justification': 'j'}, schema)
    # ... and an empty payload is rejected (the flat schema forces 'name').
    try:
        jsonschema.validate({}, schema)
    except jsonschema.ValidationError:
        pass
    else:
        raise AssertionError('empty {} must be rejected by the flat propose_skill schema')
