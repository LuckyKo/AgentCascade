"""Tests for the optional typed inter-agent contracts feature.

Covers the standalone validate_response primitive and the CONTRACTS registry —
the two things that carry real logic. The tool-param wiring (expect/payload) is
purely additive and gated on the param being present, so omitted-param behavior
is unchanged by construction.
"""

import dataclasses
import sys

import pytest

sys.path.insert(0, '.')  # not needed under pytest, harmless; keeps direct runs working

from agent_cascade.tools.contracts import (CONTRACTS, CompactionReviewOutput, CompressorOutput,
                                           ResearcherOutput, ReviewerOutput, SecurityGuardOutput,
                                           SkillAdvisorOutput, CoderOutput,
                                           validate_response)


def test_validate_response_valid_json_block():
    text = 'Worked on it.\n```json\n{"files_changed": ["a.py", "b.py"], "tests_passed": 5, ' \
           '"tests_failed": 0, "summary": "ok"}\n```'
    valid, err, data = validate_response(text, CoderOutput)
    assert valid is True
    assert err == ''
    assert isinstance(data, CoderOutput)
    assert data.files_changed == ['a.py', 'b.py']
    assert data.tests_passed == 5


def test_validate_response_missing_required_field():
    text = '```json\n{"files_changed": ["a.py"]}\n```'
    valid, err, data = validate_response(text, ReviewerOutput)
    assert valid is False
    assert 'verdict' in err  # verdict is the only required ReviewerOutput field
    assert data is None


def test_validate_response_no_json_block():
    valid, err, data = validate_response('just prose, no json anywhere', CoderOutput)
    assert valid is False
    assert err == 'no JSON block found'
    assert data is None


def test_validate_response_wrong_field_type():
    text = '```json\n{"files_changed": "not-a-list"}\n```'
    valid, err, data = validate_response(text, CoderOutput)
    assert valid is False
    assert 'files_changed' in err
    assert data is None


def test_validate_response_bare_trailing_json():
    valid, err, data = validate_response('Done.\n{"verdict": "APPROVE", "findings": []}', ReviewerOutput)
    assert valid is True
    assert data.verdict == 'APPROVE'
    assert data.findings == []


def test_contracts_registry_has_expected_agents():
    for name in ('coder', 'reviewer', 'researcher'):
        assert name in CONTRACTS
        contract = CONTRACTS[name]
        assert contract.agent_class == name
        assert contract.output_schema is not None


def test_coder_output_dataclass_fields():
    names = [f.name for f in dataclasses.fields(CoderOutput)]
    assert names == ['files_changed', 'tests_passed', 'tests_failed', 'summary']
    assert ResearcherOutput(plan_path='p', findings=[]) is not None


@pytest.mark.parametrize('key,schema,good', [
    ('security', SecurityGuardOutput, '{"verdict": "approve", "justification": "ok"}'),
    ('skill_advisor', SkillAdvisorOutput, '{"verdict": "deny", "reason": "trivial", "recommended_skills": [], "suggestion_action": "handle_directly"}'),
    ('compressor', CompressorOutput, '{"summary": "body", "caption": "c"}'),
    ('compaction_reviewer', CompactionReviewOutput, '{"is_pass": true, "missing_items": []}'),
])
def test_new_contracts_membership_and_valid(key, schema, good):
    assert key in CONTRACTS and CONTRACTS[key].output_schema is schema
    valid, err, data = validate_response(f'```json\n{good}\n```', schema)
    assert valid is True and err == '' and isinstance(data, schema)


@pytest.mark.parametrize('schema,missing,good', [
    (SecurityGuardOutput, 'verdict', '{"verdict": "deny"}'),
    (SkillAdvisorOutput, 'verdict', '{"verdict": "ambiguous"}'),
    (CompressorOutput, 'summary', '{"summary": "x"}'),
    (CompactionReviewOutput, 'is_pass', '{"is_pass": false, "missing_items": ["a"]}'),
])
def test_new_contracts_missing_required_and_wrong_type(schema, missing, good):
    valid, err, data = validate_response('```json\n{}\n```', schema)
    assert valid is False and missing in err and data is None
    bad = good.replace('"deny"', '1').replace('"ambiguous"', '1').replace('"x"', '1').replace('false', '"no"')
    valid, err, data = validate_response(f'```json\n{bad}\n```', schema)
    assert valid is False and missing in err and data is None
    valid, err, _ = validate_response('no json here', schema)
    assert valid is False and err == 'no JSON block found'




if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
