"""BUG_0329 (Increment B) — conditional-`required` schema branch tests.

Increment B tightened four tool schemas. Two still use JSON-Schema conditionals, so the
schema enforces the rule the in-tool guard/dispatch already enforces:

  * edit_file     : ``delete_and_insert`` needs ``range``; every other mode needs ``old_content``
  * media_gen     : ``backend`` is required for generation UNLESS ``prompt`` is ``__help``

Two were FLATTENED to permissive flat object schemas under BUG_0480 (a top-level anyOf with
required-only branches degenerates Strata's schema->grammar compiler into unconstrained
any-JSON that permits {}); the in-tool guard/dispatch is authoritative, NOT the schema:

  * propose_skill : only ``name`` is required; create-vs-rate is enforced by the ``call()`` guard
  * call_cli_agent: no field required; the three call modes are enforced by the dispatch

For each schema we assert BOTH directions of the quality bar:
  (a) a previously-valid call still validates,
  (b) the documented-invalid call (missing the branch-required field) is rejected — for the
      two conditional tools, by the schema; for the two flattened tools, by the guard/dispatch.

These validate the schema DIRECTLY (``jsonschema``) rather than driving ``.call()``:
several of these tools build their schema for the model but do not run
``_verify_json_format_args`` on the call path, and the proxy tools are intercepted
by the ExecutionEngine, so the schema is the thing under test. ``tests/
tools/test_tool_schema_registry.py`` is the complementary build-time invariant
(every advertised schema is a well-formed ``additionalProperties:false`` object).
"""

import json
from types import SimpleNamespace

import jsonschema
import pytest

import agent_cascade.tools.custom.file_ops  # noqa: F401 - registers edit_file
import agent_cascade.tools.media_gen  # noqa: F401 - registers media_gen
import agent_cascade.tools.custom.propose_skill  # noqa: F401 - registers propose_skill
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.tools._agent_instance_proxy import _build_schema_from_metadata
from agent_cascade.tools.base import TOOL_REGISTRY


def _schema(name):
    """Return the parameters block of a registered (static) tool."""
    return TOOL_REGISTRY[name].parameters


def _is_valid(schema, instance):
    """True if ``instance`` satisfies ``schema`` (schema itself first checked valid)."""
    validator = jsonschema.validators.validator_for(schema)
    validator.check_schema(schema)  # raises SchemaError if the schema is malformed
    errors = list(validator(schema).iter_errors(instance))
    return not errors


# ── shared contract: every tightened schema keeps additionalProperties:false ──
def test_all_increment_b_schemas_are_closed_objects():
    for name in ('edit_file', 'media_gen', 'propose_skill'):
        params = _schema(name)
        assert params['type'] == 'object'
        assert params.get('additionalProperties') is False, f'{name} must stay additionalProperties:false'
    cli = _build_schema_from_metadata('call_cli_agent', TOOL_METADATA['call_cli_agent'])['parameters']
    assert cli['type'] == 'object'
    assert cli.get('additionalProperties') is False


# ── edit_file: if(match_mode==delete_and_insert) -> range, else -> old_content ──
def test_edit_file_if_then_else_branches():
    schema = _schema('edit_file')

    # (a) previously-valid non-d&i call (the old flat required: path, old_content, new_content)
    assert _is_valid(schema, {
        'path': 'a.txt', 'old_content': 'x', 'new_content': 'y', 'match_mode': 'exact',
    })
    # (a) previously-valid d&i call carrying a range
    assert _is_valid(schema, {
        'path': 'a.txt', 'new_content': 'y', 'range': '3:5', 'match_mode': 'delete_and_insert',
    })
    # (b) d&i WITHOUT range is now rejected (it was a runtime error in the OM before)
    assert not _is_valid(schema, {
        'path': 'a.txt', 'new_content': 'y', 'match_mode': 'delete_and_insert',
    })
    # (b) non-d&i WITHOUT old_content is rejected (else branch)
    assert not _is_valid(schema, {
        'path': 'a.txt', 'new_content': 'y', 'match_mode': 'exact',
    })
    # non-d&i with no explicit match_mode also needs old_content (else branch fires)
    assert not _is_valid(schema, {'path': 'a.txt', 'new_content': 'y'})
    # d&i may still carry old_content too (then only mandates range) — not rejected
    assert _is_valid(schema, {
        'path': 'a.txt', 'old_content': 'x', 'new_content': 'y', 'range': '3:5',
        'match_mode': 'delete_and_insert',
    })


def test_edit_file_old_content_not_flat_required():
    """The ''-sentinel is gone: old_content is no longer flat-required (it's conditional)."""
    schema = _schema('edit_file')
    assert 'old_content' not in schema['required']
    assert set(schema['required']) == {'path', 'new_content'}


def test_edit_file_conditional_required_names_field_not_empty_list():
    """BUG_0329 (Increment B POLISH) base.py regression.

    A conditional (allOf if/then/else) required-miss used to surface as
    'missing required parameter(s): []' because base.py recomputes `missing` from the
    FLAT top-level required (both present). It must now name the failing branch field via
    jsonschema's own message. The flat top-level required path must remain byte-identical.
    """
    inst = TOOL_REGISTRY['edit_file'].__new__(TOOL_REGISTRY['edit_file'])  # validation needs no init deps

    # conditional miss: delete_and_insert without 'range' -> names 'range', NOT an empty list
    with pytest.raises(ValueError) as exc:
        inst._verify_json_format_args({'path': 'a.txt', 'new_content': 'y', 'match_mode': 'delete_and_insert'})
    msg = str(exc.value)
    assert "'range'" in msg and 'required property' in msg, msg
    assert 'missing required parameter(s)' not in msg, msg

    # flat miss: top-level 'path' absent -> legacy 'missing required parameter(s): [..]' names path
    with pytest.raises(ValueError) as exc:
        inst._verify_json_format_args({'new_content': 'y', 'match_mode': 'exact'})
    msg = str(exc.value)
    assert 'missing required parameter(s)' in msg and "'path'" in msg, msg


# ── edit_file: runtime .call() d&i success (schema is not the whole story) ──
def test_edit_file_delete_and_insert_call_succeeds_runtime():
    """BUG_0573 C1: drive the real tool path, not just jsonschema.

    The conditional allOf makes ``old_content`` required only for non-d&i modes; the
    tool-layer ``validate_args`` gate that ``EditFile.call()`` traverses must accept a
    d&i payload that omits ``old_content`` and instead carries ``range``. Schema-level
    tests above never reach this, and ``test_edit_file_modes`` drives the OperationManager
    directly (bypassing the schema), so this closes the tool-layer gap.
    """
    from agent_cascade.tools.custom.file_ops import EditFile

    captured = {}

    class _RecordingOM:
        def edit_file(self, path, agent_name=None, old_content=None, new_content=None,
                      match_mode='exact', range_param=None, occurrence=None,
                      justification='', dry_run=False):
            captured.update({'old_content': old_content, 'match_mode': match_mode,
                             'range_param': range_param})
            return 'edited'

    pool = SimpleNamespace(operation_manager=_RecordingOM(), settings=None)
    tool = EditFile(agent_pool=pool, agent_name='tester')

    # d&i with NO old_content — must pass the tool-layer gate and reach the operation manager.
    result = tool.call(json.dumps({
        'path': 'a.txt', 'new_content': 'X\nY\n',
        'match_mode': 'delete_and_insert', 'range': '3:5',
    }))

    assert captured, f'd&i call did not reach the operation manager: {result!r}'
    assert not str(result).startswith('ERROR'), f'runtime gate rejected a valid d&i call: {result!r}'
    assert captured['match_mode'] == 'delete_and_insert', captured
    assert captured['range_param'] == '3:5', captured
    assert captured['old_content'] is None, f'd&i must not require/invent old_content: {captured!r}'


# ── media_gen: backend required UNLESS prompt == __help (case-insensitive) ──
def test_media_gen_backend_or_help_anyof():
    schema = _schema('media_gen')

    # (a) real generation with a backend
    assert _is_valid(schema, {'backend': 'comfyui', 'prompt': 'a cat'})
    # (a) text-output backend: backend present, no prompt — valid (reference_file-driven)
    assert _is_valid(schema, {'backend': 'voice_to_text', 'reference_file': 'a.wav'})
    # (a) the help sentinel, no backend
    assert _is_valid(schema, {'prompt': '__help'})
    # (a) help sentinel is case-insensitive/after-strip, mirroring call()'s gate
    assert _is_valid(schema, {'prompt': '  __HELP  '})
    # (b) no backend and not help → rejected (failed at runtime anyway)
    assert not _is_valid(schema, {'prompt': 'a cat'})
    assert not _is_valid(schema, {})
    # extra unknown property rejected (additionalProperties:false)
    assert not _is_valid(schema, {'backend': 'comfyui', 'prompt': 'a cat', 'bogus': 1})


def test_media_gen_runtime_validation_enforces_anyof():
    """media_gen.call() runs _verify_json_format_args, so the anyOf is hard-enforced.
    Exercise the real boundary (no generation is triggered: validation fails first).
    """
    media_gen_cls = TOOL_REGISTRY['media_gen']
    inst = media_gen_cls()

    # valid: a backend + prompt passes validation (returns the parsed dict)
    assert inst._verify_json_format_args('{"backend": "comfyui", "prompt": "a cat"}') == {
        'backend': 'comfyui', 'prompt': 'a cat',
    }
    # valid: the __help sentinel (no backend) passes validation
    assert inst._verify_json_format_args('{"prompt": "__help"}') == {'prompt': '__help'}
    # the anyOf/pattern failure surfaces as jsonschema.ValidationError from _verify...
    with pytest.raises(jsonschema.exceptions.ValidationError):
        inst._verify_json_format_args('{"prompt": "a cat"}')
    # ...and call() must handle it gracefully (no unhandled crash), returning an error result.
    result = inst.call('{"prompt": "a cat"}')
    assert result and str(result[0].text).startswith('ERROR: Invalid media_gen parameters')
    result = inst.call('{}')
    assert result and str(result[0].text).startswith('ERROR: Invalid media_gen parameters')


# ── propose_skill: rate-only OR create/update; NO multipleOf (coerce only bounds) ──
def test_propose_skill_rate_or_create_flat_schema():
    schema = _schema('propose_skill')

    # BUG_0480: the model-facing schema is FLAT (no top-level anyOf) so Strata's
    # schema->grammar compiler forces the fields. Only 'name' is required; the
    # create-vs-rate modes are enforced by the authoritative in-tool guard, NOT the schema.
    assert schema.get('type') == 'object'
    assert 'anyOf' not in schema and 'oneOf' not in schema
    assert schema.get('required') == ['name']

    # All well-formed calls are schema-valid (the flat schema only forces 'name').
    assert _is_valid(schema, {'name': 's', 'rating': 7.5})
    assert _is_valid(schema, {'name': 's', 'skill_content': '...md', 'justification': 'why'})
    assert _is_valid(schema, {'name': 's', 'skill_content': '...md', 'justification': 'why', 'rating': 8})
    # Permissive: create-without-justification and name-only are schema-valid now
    # (the guard, not the schema, enforces the modes).
    assert _is_valid(schema, {'name': 's', 'skill_content': '...md'})
    assert _is_valid(schema, {'name': 's'})
    # no multipleOf: _coerce_rating enforces only [0,10], not 0.5 steps
    assert 'multipleOf' not in schema['properties']['rating']
    assert _is_valid(schema, {'name': 's', 'rating': 7.3})

    # The authoritative in-tool guard rejects a create missing 'justification' (the schema is
    # advisory-only; propose_skill uses parse_tool_params, not _verify_json_format_args).
    assert _is_valid(schema, {'name': 's', 'skill_content': '...md', 'rating': 8})
    from types import SimpleNamespace
    guard_result = TOOL_REGISTRY['propose_skill'](
        agent_pool=SimpleNamespace(skill_manager=object()),
    ).call('{"name": "s", "skill_content": "...md", "rating": 8}')
    assert 'justification' in guard_result and 'required' in guard_result, guard_result


# ── call_cli_agent (proxy-built): status OR tool_id+task OR harness+task ──
def _call_cli_agent_schema():
    return _build_schema_from_metadata(
        'call_cli_agent', TOOL_METADATA['call_cli_agent'],
    )['parameters']


def test_call_cli_agent_launch_status_control_flat_schema():
    schema = _call_cli_agent_schema()

    # BUG_0480: the model-facing schema is FLAT (no top-level anyOf) so Strata's
    # schema->grammar compiler forces the fields. 'required' is empty; the three call
    # modes (introspect / control / launch) are enforced by the in-tool dispatch, NOT the schema.
    assert schema.get('type') == 'object'
    assert 'anyOf' not in schema and 'oneOf' not in schema
    assert schema.get('required') == []

    # (a) introspection
    assert _is_valid(schema, {'status': True})
    # (a) control of a background run
    assert _is_valid(schema, {'tool_id': 5, 'task': '__status', 'execution_mode': 'async'})
    # (a) launch
    assert _is_valid(schema, {'harness': 'claude_code', 'task': 'build the thing'})
    # (a) launch with extra RW mounts alongside the primary workspace
    assert _is_valid(schema, {
        'harness': 'claude_code', 'task': 'build the thing', 'extra_paths': ['/a', '/b'],
    })
    # Permissive: the flat schema forces no field, so partial calls are schema-valid now
    # (the in-tool dispatch enforces the modes).
    assert _is_valid(schema, {'harness': 'claude_code'})
    assert _is_valid(schema, {'tool_id': 5})
    assert _is_valid(schema, {})
    # extra_paths must be an array of strings, not a scalar
    assert not _is_valid(schema, {
        'harness': 'claude_code', 'task': 'x', 'extra_paths': '/a',
    })
    # permission_posture was removed from the LLM-facing schema (was a deprecated constant);
    # it is now an unknown key -> rejected (additionalProperties:false).
    assert not _is_valid(schema, {
        'harness': 'claude_code', 'task': 'x', 'permission_posture': 'acceptEdits',
    })
