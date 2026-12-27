"""BUG_0739 wiring tests (hard cut): JSON-only output contracts at every site.

No flag, no marker fallback — DNA prompts demand JSON; parsers validate via
contracts.py schemas. Marker input is now ambiguous/fail-open, never parsed.
"""
import threading
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.tools.contracts import (CompactionReviewOutput, CompressorOutput,
                                           ResearcherOutput, validate_response)


def _pool():
    pool = MagicMock()
    pool.stopped = False
    pool.session_name = 'TestCaller'
    pool.api_router = None
    pool.get_agent.return_value = MagicMock()
    pool._execution = MagicMock()
    pool.instance_state = {}
    return pool


# ── Validator: omitted default_factory field ─────────────────────────────────

def test_validate_response_omitted_default_factory_field_validates():
    # HEAD required every field with default is MISSING (default_factory ignored),
    # so this failed before the fix; now findings defaults to [].
    valid, err, data = validate_response('```json\n{"plan_path": "p"}\n```', ResearcherOutput)
    assert valid is True and err == ''
    assert data.plan_path == 'p' and data.findings == []


def test_contract_violation_is_hard_fail_not_transient_retry():
    from agent_cascade.compression.helpers import _is_transient_compression_miss
    assert _is_transient_compression_miss(RuntimeError('timeout after 60s')) is False
    assert _is_transient_compression_miss(RuntimeError('output missing JSON summary block')) is True
    assert _is_transient_compression_miss(RuntimeError('Agent returned an empty summary')) is True


# ── Skill advisor ────────────────────────────────────────────────────────────

class _SM:
    def __init__(self, names):
        self._names = list(names)

    def get_advisor_candidate_names(self):
        return set(self._names)

    def get_all_metadata(self, include_active_only=False):
        return [{'name': n, 'description': f'desc {n}'} for n in self._names]

    def get_skill_names(self):
        return list(self._names)

    def _ensure_discovered(self):
        pass

    def get_rating_average(self, name):
        return None

    def load_full_instructions(self, name):
        return f"# {name}\ninstructions"


def _advisor_result(text, latency=12.0):
    r = MagicMock()
    r.was_timeout = False
    r.was_error = False
    r.output_text = text
    r.latency_ms = latency
    return r


def test_advisor_prompt_demands_json_verdict():
    from agent_cascade.skills.advisor import build_skill_advisor_prompt
    prompt = build_skill_advisor_prompt(_SM(['a-skill']), 'task', '', 'coder', 'Maine')
    assert '"verdict": "approve"' in prompt  # DNA SKILL_ADVISOR_PROMPT JSON template
    assert 'recommended_skills' in prompt


def test_advisor_json_maps_and_gates_suggestions_on_deny(caplog):
    from agent_cascade.skills.advisor import run_skill_advisor
    payload = ('```json\n{"verdict": "deny", "reason": "trivial", '
               '"recommended_skills": ["Docker-Best-Practices", "docker-best-practices", '
               '"self-augmentation", "bogus", null], "task_notes": "n", '
               '"suggestion_action": "handle-directly", "suggestion_hint": "do it", '
               '"retry_task": "bigger task"}\n```')
    with caplog.at_level('INFO'):
        with patch('agent_cascade.advisor_runner.run_lightweight_advisor',
                   return_value=_advisor_result(payload)):
            r = run_skill_advisor(_pool(), _SM(['docker-best-practices']), 'task', 'ctx', 'coder', 'Maine')
    assert r.verdict == 'deny'
    # Case-insensitive canonical, self-augmentation/unknown/None skipped, deduped.
    assert r.recommended_skills == ['docker-best-practices']
    assert r.suggestion_action == 'handle_directly'
    assert r.suggestion_hint == 'do it' and r.retry_task == 'bigger task'
    assert '[SKILL-ADVISOR] verdict=deny' in caplog.text  # telemetry preserved on contract path


def test_advisor_json_approve_gates_suggestion_fields():
    from agent_cascade.skills.advisor import run_skill_advisor
    payload = ('```json\n{"verdict": "approve", "reason": "ok", "recommended_skills": [], '
               '"suggestion_action": "handle_directly", "suggestion_hint": "h", '
               '"retry_task": "t"}\n```')
    with patch('agent_cascade.advisor_runner.run_lightweight_advisor',
               return_value=_advisor_result(payload)):
        r = run_skill_advisor(_pool(), _SM(['a']), 'task', 'ctx', 'coder', 'Maine')
    assert r.verdict == 'approve'
    assert r.suggestion_action == '' and r.suggestion_hint == '' and r.retry_task == ''


def test_advisor_marker_output_is_ambiguous_not_parsed():
    # Hard cut: legacy [VERDICT]/[SKILLS] markers are no longer a wire format.
    from agent_cascade.skills.advisor import run_skill_advisor
    text = '[SKILLS] a-skill, bogus\n[NOTES] pin tags\n[VERDICT] APPROVE — good'
    with patch('agent_cascade.advisor_runner.run_lightweight_advisor',
               return_value=_advisor_result(text)):
        r = run_skill_advisor(_pool(), _SM(['a-skill']), 'task', 'ctx', 'coder', 'Maine')
    assert r.verdict == 'ambiguous' and r.recommended_skills == []


# ── Compressor (invoke_compression_agent) ────────────────────────────────────

def test_compressor_passes_contract_schema_and_json_prompt():
    from agent_cascade.compression import agent_invoker
    captured = {}

    def fake_acquire(engine, agent_class, reuse_name, key, prompt, caller, rid):
        captured['prompt'] = prompt
        inst = MagicMock()
        inst._compression_lock.__enter__ = lambda s: None
        inst._compression_lock.__exit__ = lambda s, *a: None
        inst.conversation = [{'role': 'system', 'content': 'sys'}]
        return inst, False, key

    def fake_execute(*args, **kwargs):
        captured['kwargs'] = kwargs
        return 'summary', ''

    with patch('agent_cascade.execution_engine.ExecutionEngine', return_value=MagicMock()), \
         patch.object(agent_invoker.compressor_reuse, 'acquire_compressor_agent',
                      side_effect=fake_acquire), \
         patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                      side_effect=fake_execute):
        summary, caption = agent_invoker.invoke_compression_agent(
            agent_pool=_pool(), target_messages=[{'role': 'user', 'content': 'hi'}],
            caller_name='TestCaller')
    assert (summary, caption) == ('summary', '')
    # Summary sites parse JSON unconditionally in _execute… (no schema kwarg
    # needed); only the reviewer passes a non-summary schema for raw return.
    assert 'contract_schema' not in captured['kwargs']
    assert '{"summary": "...", "caption": "..."}' in captured['prompt']


# ── Compaction reviewer ──────────────────────────────────────────────────────

def test_reviewer_validates_returned_raw_json():
    from agent_cascade.compression import agent_invoker
    captured = {}

    def fake_acquire(engine, agent_class, reuse_name, key, prompt, caller, rid):
        captured['prompt'] = prompt
        return MagicMock(), False, key

    def fake_execute(*args, **kwargs):
        captured['kwargs'] = kwargs
        return '```json\n{"is_pass": false, "missing_items": ["detail"]}\n```', ''

    with patch('agent_cascade.execution_engine.ExecutionEngine', return_value=MagicMock()), \
         patch.object(agent_invoker.compressor_reuse, 'acquire_compressor_agent',
                      side_effect=fake_acquire), \
         patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                      side_effect=fake_execute):
        is_pass, missing = agent_invoker.invoke_compaction_reviewer(
            _pool(), 'incoming', 'outgoing', 'TestCaller')
    assert is_pass is False and missing == ['detail']
    assert captured['kwargs']['contract_schema'] is CompactionReviewOutput
    assert '"is_pass"' in captured['prompt']  # DNA COMPACTION_REVIEWER_PROMPT JSON template


def test_reviewer_unparseable_json_fails_open():
    from agent_cascade.compression import agent_invoker

    def fake_acquire(engine, agent_class, reuse_name, key, prompt, caller, rid):
        return MagicMock(), False, key

    with patch('agent_cascade.execution_engine.ExecutionEngine', return_value=MagicMock()), \
         patch.object(agent_invoker.compressor_reuse, 'acquire_compressor_agent',
                      side_effect=fake_acquire), \
         patch.object(agent_invoker, '_execute_compressor_and_extract_summary',
                      return_value=('not json', '')):
        is_pass, missing = agent_invoker.invoke_compaction_reviewer(
            _pool(), 'incoming', 'outgoing', 'TestCaller')
    assert is_pass is True and missing == []  # reachable fail-open, not dead code


# ── Security handler prompt ──────────────────────────────────────────────────

def test_security_prompt_demands_json_verdict():
    from agent_cascade import security_handler as sh
    handler = sh.SecurityAdvisorHandler(_pool(), {}, MagicMock(), MagicMock(), MagicMock())
    handler.agent_pool.operation_manager.base_dir = '/tmp'
    handler.agent_pool.operation_manager.extra_work_folders_ro = []
    handler.agent_pool.operation_manager.extra_work_folders_rw = []
    captured = {}

    def fake_acquire(**kw):
        captured['task'] = kw['task']
        return MagicMock(), False, 'Security_rid1'

    with patch.object(sh, '_get_security_check_lock', return_value=threading.RLock()), \
         patch('agent_cascade.execution_engine.ExecutionEngine', return_value=MagicMock()), \
         patch.object(sh.security_reuse, 'acquire_security_agent', side_effect=fake_acquire):
        from agent_cascade.prompts.dna import SECURITY_ADVISOR_PROMPT
        handler._build_prompt_and_engine(
            {'tool_name': 'shell_cmd', 'description': 'd', 'tool_args': {}}, 'rid1',
            'Maine', SECURITY_ADVISOR_PROMPT, 3600.0)
    assert '"verdict": "approve"' in captured['task']  # DNA SECURITY_ADVISOR_PROMPT JSON template
    assert 'justification' in captured['task']
