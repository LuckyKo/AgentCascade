"""BUG_0788 — per-instance prompt_cache_key tracking and wire push.

Covers the producer side of prompt-cache locality:
  * AgentInstance mints a stable UUID4 hex key once per genuine instance.
  * Lifecycle reuse keeps the key; force_fresh / active replacement mints a new one.
  * Snapshot capture/restore and bare-log session restore carry the key verbatim;
    legacy envelopes without it fall back to a fresh mint.
  * ``_build_merged_cfg`` injects the instance key for OAI-compatible backends and
    lets an explicit template / override / endpoint / extra_body key win.
  * The OAI allowlist passes the key through ``_chat_stream`` and ``_chat_no_stream``.
"""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.engine.llm_call import LLMCallMixin
from agent_cascade.lifecycle_manager import AgentLifecycleManager
from agent_cascade.llm import oai as oai_mod
from agent_cascade.llm.schema import Message
from agent_cascade.pool.session_io import SessionIOMixin

SENTINEL_KEY = 'fedcba9876543210fedcba9876543210'
INSTANCE_KEY = '0123456789abcdef0123456789abcdef'


def _make_instance(name='coder'):
    return AgentInstance(
        instance_name=name,
        agent_class='coder',
        conversation=[Message(role='system', content='sys')],
        created_at=time.monotonic(),
        last_activity=time.monotonic(),
        latest_marker_index=0,
        parent_instance='Main',
    )


def _assert_uuid4_hex(key):
    assert isinstance(key, str) and key
    parsed = UUID(key)
    assert parsed.version == 4
    assert key == parsed.hex


# ── Minting & lifecycle identity ─────────────────────────────────────────────


def test_new_instance_mints_distinct_uuid4_keys():
    first, second = _make_instance('a'), _make_instance('b')
    _assert_uuid4_hex(first.prompt_cache_key)
    _assert_uuid4_hex(second.prompt_cache_key)
    assert first.prompt_cache_key != second.prompt_cache_key


def _mgr_pool():
    pool = MagicMock()
    pool._resolve_instance_name = lambda n: n
    pool.instances = {}
    pool._update_child_relationship = lambda *a, **k: None
    pool._children_lock = threading.RLock()
    pool._pool_lock = threading.RLock()
    pool.terminated_instances = set()
    pool._compute_template_hash = lambda agent_class, instance=None: 'hash'
    return pool


def test_lifecycle_reuse_keeps_key():
    pool = _mgr_pool()
    prior = _make_instance('worker')
    prior.prompt_cache_key = SENTINEL_KEY
    pool.instances['worker'] = prior
    mgr = AgentLifecycleManager(pool)
    inst, is_reuse, _ = mgr.find_or_create_instance(
        'coder', 'worker', 'Main', 0, force_fresh=False)
    assert is_reuse is True
    assert inst.prompt_cache_key == SENTINEL_KEY


def test_lifecycle_force_fresh_and_active_replacement_mint_new_key():
    pool = _mgr_pool()
    prior = _make_instance('worker')
    prior.prompt_cache_key = SENTINEL_KEY
    prior.state = AgentState.RUNNING
    pool.instances['worker'] = prior
    mgr = AgentLifecycleManager(pool)

    fresh, is_reuse, _ = mgr.find_or_create_instance(
        'coder', 'worker', 'Main', 0, force_fresh=True)
    assert is_reuse is False
    assert fresh.prompt_cache_key != SENTINEL_KEY
    _assert_uuid4_hex(fresh.prompt_cache_key)

    prior2 = _make_instance('worker')
    prior2.prompt_cache_key = SENTINEL_KEY
    prior2.state = AgentState.RUNNING
    pool.instances['worker'] = prior2
    replaced, is_reuse, _ = mgr.find_or_create_instance(
        'coder', 'worker', 'Main', 0, force_fresh=False)
    assert is_reuse is False
    assert replaced.prompt_cache_key != SENTINEL_KEY
    _assert_uuid4_hex(replaced.prompt_cache_key)


# ── Merge injection & explicit-key precedence ────────────────────────────────


class _FakeLLM:
    def __init__(self, generate_cfg=None, support_prompt_cache_key=True):
        self.generate_cfg = generate_cfg or {}
        self.support_prompt_cache_key = support_prompt_cache_key


def _fake_instance(override=None, key=INSTANCE_KEY):
    return SimpleNamespace(
        prompt_cache_key=key,
        _generate_cfg_override=override,
        _pool_ref=None,
        agent_class='coder',
    )


class TestBuildMergedCfgPromptCacheKey:
    def test_injects_instance_key_for_supporting_backend(self):
        merged = LLMCallMixin._build_merged_cfg(_FakeLLM(), _fake_instance())
        assert merged.get('prompt_cache_key') == INSTANCE_KEY

    def test_absent_for_unsupported_backend(self):
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM(support_prompt_cache_key=False), _fake_instance())
        assert 'prompt_cache_key' not in merged

    def test_template_default_wins(self):
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'prompt_cache_key': 'template-key'}), _fake_instance())
        assert merged.get('prompt_cache_key') == 'template-key'

    def test_instance_override_wins(self):
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'prompt_cache_key': 'template-key'}),
            _fake_instance(override={'prompt_cache_key': 'override-key'}))
        assert merged.get('prompt_cache_key') == 'override-key'

    def test_endpoint_layer_wins(self):
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM({'prompt_cache_key': 'template-key'}),
            _fake_instance(override={'prompt_cache_key': 'override-key'}),
            endpoint_cfg={'prompt_cache_key': 'endpoint-key'})
        assert merged.get('prompt_cache_key') == 'endpoint-key'

    def test_explicit_key_in_endpoint_extra_body_suppresses_injection(self):
        merged = LLMCallMixin._build_merged_cfg(
            _FakeLLM(), _fake_instance(),
            endpoint_cfg={'extra_body': {'prompt_cache_key': 'extra-key'}})
        assert merged.get('extra_body', {}).get('prompt_cache_key') == 'extra-key'
        assert merged.get('prompt_cache_key') != INSTANCE_KEY


# ── Snapshot capture/restore ─────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


def _capture_fleet_with_key(pool, tmp_path, monkeypatch, key):
    from tests._snapshot_fleet_double import ROOT, make_fleet, write_jsonl
    make_fleet(pool, tmp_path, monkeypatch)
    pool.instances[ROOT].prompt_cache_key = key
    for name, fn in [(ROOT, 'maine.jsonl'), ('coder_worker1', 'worker.jsonl'),
                     ('coder_parked', 'parked.jsonl'), ('coder_plain', 'plain.jsonl')]:
        write_jsonl(tmp_path / fn, name, 2)
    return ROOT


def test_snapshot_roundtrip_preserves_prompt_cache_key(tmp_path, monkeypatch):
    from agent_cascade.snapshot import capture_fleet_snapshot, restore_fleet_snapshot
    from tests._snapshot_fleet_double import PoolDouble
    pool = PoolDouble(log_dir=tmp_path)
    root = _capture_fleet_with_key(pool, tmp_path, monkeypatch, SENTINEL_KEY)

    env = capture_fleet_snapshot(pool)
    assert env.instances[root].clocks.get('prompt_cache_key') == SENTINEL_KEY

    with pool._pool_lock:
        pool.instances.clear()
    pool._execution.active_stack.clear()
    restore_fleet_snapshot(pool, env)

    assert pool.instances[root].prompt_cache_key == SENTINEL_KEY


def test_snapshot_legacy_without_key_mints_fresh(tmp_path, monkeypatch):
    from agent_cascade.snapshot import capture_fleet_snapshot, restore_fleet_snapshot
    from tests._snapshot_fleet_double import PoolDouble
    pool = PoolDouble(log_dir=tmp_path)
    root = _capture_fleet_with_key(pool, tmp_path, monkeypatch, SENTINEL_KEY)

    env = capture_fleet_snapshot(pool)
    env.instances[root].clocks.pop('prompt_cache_key', None)

    with pool._pool_lock:
        pool.instances.clear()
    pool._execution.active_stack.clear()
    restore_fleet_snapshot(pool, env)

    restored_key = pool.instances[root].prompt_cache_key
    assert restored_key != SENTINEL_KEY
    _assert_uuid4_hex(restored_key)


class _FakeInstanceLogger:
    def __init__(self, *a, **k):
        pass

    def rewrite_log_with_history(self, *a, **k):
        return None


class _SessionPool(SessionIOMixin):
    def __init__(self):
        self.instances = {}
        self._instances_version = 0
        self.instance_summaries = {}
        self.terminated_instances = set()
        self._pool_lock = threading.RLock()
        self._execution = SimpleNamespace(_state_lock=threading.RLock())
        self._logger = SimpleNamespace(
            _lock=threading.RLock(), _loggers={}, log_dir='.', workspace_dir=None)

    def _dismiss_all_instances(self, exclude=None):
        return 0

    def _resolve_instance_name(self, name):
        return str(name).strip() if name else 'RecoveredSession'


def _session_log(instance_name, current_log_path):
    lines = [
        json.dumps({'metadata': {'instance_name': instance_name,
                                 'current_log_path': current_log_path,
                                 'agent_class': 'Orchestrator'}}),
        json.dumps({'role': 'system', 'content': 'You are a test orchestrator.'}),
        json.dumps({'role': 'user', 'content': 'Do the thing.'}),
    ]
    return '\n'.join(lines)


def _seed_prior_envelope(monkeypatch, tmp_path, log_path, key):
    from tests._snapshot_fleet_double import point_sessions_dir, seed_root_manifest
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(
        sessions_dir, session_id='sess_prior', instance_name='Main',
        active_log_path=log_path,
        stack_state={'instances': {'Main': {'log': {'path': log_path},
                                            'clocks': {'prompt_cache_key': key}}}})


def test_load_session_from_log_carries_prior_prompt_cache_key(monkeypatch, tmp_path):
    import agent_cascade.logger.agent_instance_logger as ail
    monkeypatch.setattr(ail, 'AgentInstanceLogger', _FakeInstanceLogger)
    log_path = 'logs/coder_Main_20150304_050607.jsonl'
    _seed_prior_envelope(monkeypatch, tmp_path, log_path, SENTINEL_KEY)
    pool = _SessionPool()
    pool.load_session_from_log(
        _session_log('Main', log_path),
        target_instance='Main', clear_sub_agents_before_load=False)
    assert pool.instances['Main'].prompt_cache_key == SENTINEL_KEY


def test_load_session_from_log_mints_when_no_prior_key(monkeypatch, tmp_path):
    import agent_cascade.logger.agent_instance_logger as ail
    from tests._snapshot_fleet_double import point_sessions_dir
    monkeypatch.setattr(ail, 'AgentInstanceLogger', _FakeInstanceLogger)
    point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    pool = _SessionPool()
    pool.load_session_from_log(
        _session_log('Main', 'logs/coder_Main.jsonl'),
        target_instance='Main', clear_sub_agents_before_load=False)
    key = pool.instances['Main'].prompt_cache_key
    _assert_uuid4_hex(key)
    assert key != SENTINEL_KEY


# ── OAI wire transport (allowlist + stream / non-stream) ─────────────────────


class _StreamDelta:
    content = 'ok'
    reasoning_content = None
    tool_calls = None


class _StreamChoice:
    delta = _StreamDelta()
    finish_reason = 'stop'


class _StreamChunk:
    choices = [_StreamChoice()]
    model = None
    usage = None


class _StreamSSE:
    data = 'chunk'

    def json(self):
        return {'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]}


class _StreamResp:
    def __init__(self):
        self._events = [_StreamSSE()]
        self._client = type('_Client', (), {
            '_process_response_data': staticmethod(
                lambda data, cast_to=None, response=None: _StreamChunk())
        })()
        self._cast_to = None
        self.response = None

    def _iter_events(self):
        return iter(self._events)

    def close(self):
        pass


class _NonStreamMsg:
    content = 'ok'
    reasoning_content = None
    tool_calls = None
    reasoning = None


class _NonStreamChoice:
    finish_reason = 'stop'
    message = _NonStreamMsg()


class _NonStreamResp:
    model = 'fake-model'
    choices = [_NonStreamChoice()]
    usage = None


def _oai_client():
    return oai_mod.TextChatAtOAI(
        {'api_base': 'http://127.0.0.1:9/v1', 'api_key': 'EMPTY', 'model': 'fake-model'})


def test_prompt_cache_key_in_allowed_llm_params():
    assert 'prompt_cache_key' in oai_mod.ALLOWED_LLM_PARAMS


@pytest.mark.parametrize('stream', [True, False])
def test_prompt_cache_key_reaches_create_for_stream_and_non_stream(stream):
    captured = {}
    llm = _oai_client()

    def _create(*args, **kwargs):
        captured['kwargs'] = kwargs
        return _StreamResp() if stream else _NonStreamResp()

    llm._chat_complete_create = _create
    ctx = (patch('agent_cascade.utils.streaming.watch_stream',
                 side_effect=lambda it, *a, **k: iter(it))
           if stream else patch.object(oai_mod, 'ALLOWED_LLM_PARAMS',
                                       oai_mod.ALLOWED_LLM_PARAMS))
    with ctx:
        result = llm.chat(messages=[Message('user', 'hi')], stream=stream,
                          extra_generate_cfg={'prompt_cache_key': INSTANCE_KEY})
        if stream:
            list(result)
    assert captured['kwargs'].get('prompt_cache_key') == INSTANCE_KEY
