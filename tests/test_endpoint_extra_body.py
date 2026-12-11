"""Unit tests for per-endpoint ``extra_body`` (general request-body passthrough).

The feature adds a general ``extra_body`` dict field to ``APIEndpoint`` so a
provider-required request-body param (e.g. kado's ``safety_identifier``) can be sent
without any provider-specific branch. The field is emitted by ``to_llm_cfg()`` as
Layer 3 of the config merge, survives ``_build_merged_cfg()``'s verbatim ``dict.update``
and the ``oai.py`` ``ALLOWED_LLM_PARAMS`` filter, and reaches ``client.chat.completions.create``
as the ``extra_body`` kwarg (the OpenAI SDK merges it into the JSON request body).

Design invariants guarded here:
  * Empty / absent ``extra_body`` → the key is NOT emitted (byte-identical to today for
    every existing endpoint) and NOT sent on the wire.
  * A non-empty dict passes through unchanged, independent of custom-sampling on/off
    (``extra_body`` is not a sampling key, so it survives the custom-sampling strip).
  * A JSON *string* (the PUT/update_endpoint path stores whatever the UI sends with no
    type coercion) is normalized to a dict; invalid JSON is dropped with a warning.
  * ``to_dict()`` / ``from_dict()`` round-trip the field for persistence.
  * Transport proof: the real ``oai.TextChatAtOAI._chat_complete_create`` closure hands
    ``extra_body`` to ``create()`` for both stream=True and stream=False; a body with no
    ``extra_body`` endpoint sends NO ``safety_identifier``.

No real LLM or network connections required — the OpenAI client is stubbed.
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure top-level imports work
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.api_router_pkg.endpoints import APIEndpoint
from agent_cascade.engine.llm_call import LLMCallMixin
from agent_cascade.llm import oai as oai_mod


# ============================================================================
# Helpers / fakes
# ============================================================================


class _FakeLLM:
    """Minimal stand-in for a template LLM object (only generate_cfg is read)."""

    def __init__(self, generate_cfg=None):
        self.generate_cfg = generate_cfg or {}


class _FakeInstance:
    """Minimal stand-in for an agent instance (agent_class + pool + override)."""

    def __init__(self, pool=None, agent_class='coder', override=None):
        self._pool = pool
        self.agent_class = agent_class
        self._generate_cfg_override = override


def _make_endpoint(extra_body=None, use_custom_sampling=False, **kw):
    ep = APIEndpoint(id='test-ep', name='Test Endpoint',
                     api_base='http://fake-api', model='fake-model')
    if extra_body is not None:
        ep.extra_body = extra_body
    ep.use_custom_sampling = use_custom_sampling
    for k, v in kw.items():
        setattr(ep, k, v)
    return ep


# ============================================================================
# 1. to_llm_cfg() — endpoint → generate_cfg emission
# ============================================================================


class TestToLlmCfg:
    def test_field_set_dict_emitted(self):
        cfg = _make_endpoint({'safety_identifier': 'ac-org-01'}).to_llm_cfg()
        assert cfg.get('extra_body') == {'safety_identifier': 'ac-org-01'}

    def test_default_empty_dict_omits_key(self):
        # A freshly constructed endpoint has extra_body == {} → key absent (byte-identical).
        ep = APIEndpoint(id='x', name='t', api_base='http://a', model='m')
        assert ep.extra_body == {}
        assert 'extra_body' not in ep.to_llm_cfg()

    def test_empty_dict_omits_key(self):
        cfg = _make_endpoint({}).to_llm_cfg()
        assert 'extra_body' not in cfg

    def test_multiple_keys_emitted_verbatim(self):
        body = {'safety_identifier': 'ac-01', 'min_tokens': 128}
        cfg = _make_endpoint(body).to_llm_cfg()
        assert cfg.get('extra_body') == body

    def test_json_string_normalized_to_dict(self):
        cfg = _make_endpoint('{"safety_identifier": "ac-01"}').to_llm_cfg()
        assert cfg.get('extra_body') == {'safety_identifier': 'ac-01'}

    def test_json_string_of_empty_dict_omits_key(self):
        # json.loads('{}') → {} is falsy → omitted (truthiness guard, no empty body sent).
        cfg = _make_endpoint('{}').to_llm_cfg()
        assert 'extra_body' not in cfg

    def test_invalid_json_string_omits_key_and_warns(self):
        ep = _make_endpoint('not-valid-json{')
        with patch('agent_cascade.api_router_pkg.endpoints.logger') as mock_logger:
            cfg = ep.to_llm_cfg()
        assert 'extra_body' not in cfg
        assert mock_logger.warning.call_count == 1

    def test_non_dict_non_str_omitted(self):
        # Defensive: a non-dict, non-string truthy value must not leak to the wire.
        cfg = _make_endpoint([1, 2, 3]).to_llm_cfg()
        assert 'extra_body' not in cfg

    def test_independent_of_custom_sampling_off(self):
        cfg = _make_endpoint({'safety_identifier': 'x'}, use_custom_sampling=False).to_llm_cfg()
        assert cfg.get('_use_custom_sampling') is False
        assert cfg.get('extra_body') == {'safety_identifier': 'x'}

    def test_coexists_with_sampling_params(self):
        cfg = _make_endpoint({'safety_identifier': 'x'}, use_custom_sampling=True,
                             temperature=0.2).to_llm_cfg()
        assert cfg.get('extra_body') == {'safety_identifier': 'x'}
        assert cfg.get('temperature') == 0.2


# ============================================================================
# 2. _build_merged_cfg() — merge pass-through
# ============================================================================


class TestBuildMergedCfg:
    def test_passes_through_from_endpoint(self):
        ep = _make_endpoint({'safety_identifier': 'ac-01'})
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'temperature': 0.7}), _FakeInstance(), endpoint_cfg=ep.to_llm_cfg())
        assert merged.get('extra_body') == {'safety_identifier': 'ac-01'}

    def test_survives_custom_sampling_strip(self):
        # When custom sampling is OFF, SAMPLING_AND_LIMIT_KEYS are stripped from lower
        # layers. extra_body is NOT a sampling key, so it must survive the strip.
        ep = _make_endpoint({'safety_identifier': 'ac-01'}, use_custom_sampling=False)
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'temperature': 0.7}), _FakeInstance(), endpoint_cfg=ep.to_llm_cfg())
        assert 'temperature' not in merged  # confirm the strip actually happened
        assert merged.get('extra_body') == {'safety_identifier': 'ac-01'}

    def test_endpoint_value_overrides_template_default(self):
        # Layer 3 (endpoint) wins over a template default that also sets extra_body.
        ep = _make_endpoint({'safety_identifier': 'ac-endpoint'})
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'extra_body': {'safety_identifier': 'ac-template'}}),
            _FakeInstance(), endpoint_cfg=ep.to_llm_cfg())
        assert merged.get('extra_body') == {'safety_identifier': 'ac-endpoint'}

    def test_no_extra_body_means_absent_from_merge(self):
        ep = _make_endpoint()  # default extra_body == {} → not emitted
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'temperature': 0.7}), _FakeInstance(), endpoint_cfg=ep.to_llm_cfg())
        assert 'extra_body' not in merged


# ============================================================================
# 3. Persistence — to_dict / from_dict round-trip
# ============================================================================


class TestPersistence:
    def test_to_dict_includes_field(self):
        ep = _make_endpoint({'safety_identifier': 'ac-01'})
        d = ep.to_dict()
        assert d.get('extra_body') == {'safety_identifier': 'ac-01'}

    def test_from_dict_round_trip(self):
        original = _make_endpoint({'safety_identifier': 'ac-01', 'min_tokens': 64})
        restored = APIEndpoint.from_dict(original.to_dict())
        assert restored.extra_body == {'safety_identifier': 'ac-01', 'min_tokens': 64}

    def test_from_dict_loads_from_raw_config_dict(self):
        # api_endpoints.json shape: extra_body is a plain dict on the endpoint record.
        raw = {
            'id': 'kado-1',
            'name': 'kado',
            'api_base': 'https://api.kado.example/v1',
            'api_key': 'EMPTY',
            'model': 'kado-model',
            'extra_body': {'safety_identifier': 'ac-org-01'},
        }
        ep = APIEndpoint.from_dict(raw)
        assert ep.extra_body == {'safety_identifier': 'ac-org-01'}
        assert ep.to_llm_cfg().get('extra_body') == {'safety_identifier': 'ac-org-01'}

    def test_from_dict_missing_key_uses_default(self):
        d = _make_endpoint({'safety_identifier': 'x'}).to_dict()
        del d['extra_body']
        restored = APIEndpoint.from_dict(d)
        assert restored.extra_body == {}

    def test_default_not_shared_between_instances(self):
        # default_factory=dict must produce independent dicts, not one shared object.
        a = APIEndpoint(id='a', name='a')
        b = APIEndpoint(id='b', name='b')
        a.extra_body['safety_identifier'] = 'set-on-a'
        assert b.extra_body == {}


# ============================================================================
# 4. OAI allowlist — extra_body must survive the strict ALLOWED_LLM_PARAMS filter
# ============================================================================


class TestOaiAllowlist:
    def test_extra_body_in_allowed_params(self):
        assert 'extra_body' in oai_mod.ALLOWED_LLM_PARAMS

    def test_survives_allowlist_filter_end_to_end(self):
        # Full flow: endpoint → to_llm_cfg → _build_merged_cfg → allowlist filter.
        ep = _make_endpoint({'safety_identifier': 'ac-01'})
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'temperature': 0.7}), _FakeInstance(), endpoint_cfg=ep.to_llm_cfg())
        filtered = {k: v for k, v in merged.items() if k in oai_mod.ALLOWED_LLM_PARAMS}
        assert filtered.get('extra_body') == {'safety_identifier': 'ac-01'}


# ============================================================================
# 5. Transport layer (the real proof) — the outgoing create() call carries it
# ============================================================================


def _build_oai_for_transport():
    """Construct a real TextChatAtOAI with an empty api_base so __init__ does NOT
    trigger _detect_context_window (which requires a truthy api_base and would HTTP GET)."""
    return oai_mod.TextChatAtOAI({'api_base': '', 'api_key': 'EMPTY', 'model': 'fake-model'})


def _make_capturing_client():
    """Return (fake_client, captured) where fake_client.chat.completions.create records kwargs."""
    captured = {}

    def _create(*args, **kwargs):
        captured['args'] = args
        captured['kwargs'] = kwargs
        # Never consumed by the closure-drive below; a MagicMock keeps create() side-effect-free.
        return MagicMock(name='create-response')

    fake_client = MagicMock(name='fake-client')
    fake_client.chat.completions.create = _create
    return fake_client, captured


def _endpoint_filtered_cfg(endpoint):
    """Run the real production transforms an endpoint's cfg passes through before create():
    to_llm_cfg → _build_merged_cfg → ALLOWED_LLM_PARAMS filter."""
    merged = LLMCallMixin._build_merged_cfg(
        _FakeLLM({}), _FakeInstance(), endpoint_cfg=endpoint.to_llm_cfg())
    return {k: v for k, v in merged.items() if k in oai_mod.ALLOWED_LLM_PARAMS}


@pytest.mark.parametrize('stream', [True, False])
def test_transport_forwards_extra_body_to_create(stream):
    ep = _make_endpoint({'safety_identifier': 'ac-test-01'},
                        api_base='http://kado.example/v1')
    filtered = _endpoint_filtered_cfg(ep)
    assert filtered.get('extra_body') == {'safety_identifier': 'ac-test-01'}  # filter kept it

    fake_client, captured = _make_capturing_client()
    obj = _build_oai_for_transport()
    with patch.object(oai_mod, '_get_cached_client', return_value=fake_client):
        obj._chat_complete_create(model='fake-model', messages=[], stream=stream, **filtered)

    assert captured['kwargs'].get('extra_body') == {'safety_identifier': 'ac-test-01'}


@pytest.mark.parametrize('stream', [True, False])
def test_transport_no_extra_body_sends_none(stream):
    # Regression guard: an endpoint with no extra_body must not introduce the key on the wire.
    ep = _make_endpoint(api_base='http://kado.example/v1')  # default extra_body == {}
    filtered = _endpoint_filtered_cfg(ep)
    assert 'extra_body' not in filtered

    fake_client, captured = _make_capturing_client()
    obj = _build_oai_for_transport()
    with patch.object(oai_mod, '_get_cached_client', return_value=fake_client):
        obj._chat_complete_create(model='fake-model', messages=[], stream=stream, **filtered)

    assert 'extra_body' not in captured['kwargs']
    assert 'safety_identifier' not in json.dumps(captured['kwargs'], default=str)
