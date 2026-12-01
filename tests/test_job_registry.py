"""Tests for JobRegistry (BUG_0377 Commit 1).

Covers the storage contract: upsert→load round-trip, tolerant reads (missing and
corrupt file → {} with no raise), builtin quick-job seeding on attach, and that a
single lock makes concurrent upserts safe (no lost writes).

Run: pytest tests/test_job_registry.py -v
"""

import json
import threading

import pytest

from agent_cascade.job_registry import (
    BUILTIN_QUICK_JOB_ID,
    JobRegistry,
    _ensure_job_registry,
    build_builtin_quick_job,
)


@pytest.fixture
def registry(tmp_path):
    return JobRegistry(tmp_path / 'jobs.json')


def test_upsert_load_round_trip(registry):
    """A job survives write → re-read, and defaults are normalized on the way in."""
    job = {'job_id': 'npc', 'system_prompt': 'You are a shopkeeper.',
           'prompt_template': 'Player says: {payload}'}
    stored = registry.upsert(job)
    assert stored['job_id'] == 'npc'
    assert stored['max_turns'] == 8  # default applied
    assert stored['enabled'] is True
    assert stored['delivery_mode'] == 'steer'

    reloaded = registry.load()
    assert reloaded['npc']['system_prompt'] == 'You are a shopkeeper.'
    # get() returns a defensive copy: mutating it must not touch the store.
    got = registry.get('npc')
    got['system_prompt'] = 'MUTATED'
    assert registry.get('npc')['system_prompt'] == 'You are a shopkeeper.'


def test_upsert_replaces_same_id(registry):
    """Upsert with an existing id overwrites in place (no duplicate under a new key)."""
    registry.upsert({'job_id': 'npc', 'system_prompt': 'v1'})
    registry.upsert({'job_id': 'npc', 'system_prompt': 'v2'})
    assert registry.get('npc')['system_prompt'] == 'v2'
    assert len(registry.all()) == 1


def test_upsert_rejects_missing_job_id(registry):
    """No usable job_id → None, and nothing is stored or written."""
    assert registry.upsert({'system_prompt': 'no id'}) is None
    assert registry.get(BUILTIN_QUICK_JOB_ID) is None  # no accidental seed here
    registry.upsert({'job_id': '   '})  # blank id
    assert registry.all() == {}


def test_upsert_coerces_bad_max_turns(registry):
    """A non-int / non-positive max_turns falls back to the default, never crashes."""
    assert registry.upsert({'job_id': 'j', 'max_turns': 'abc'})['max_turns'] == 8
    assert registry.upsert({'job_id': 'j2', 'max_turns': -1})['max_turns'] == 8


def test_effort_defaults_to_low(registry):
    """A job with no effort key stores the default notch ('low')."""
    assert registry.upsert({'job_id': 'j'})['effort'] == 'low'


def test_effort_accepts_valid_notches(registry):
    """Each valid EFFORT_LEVELS notch round-trips through upsert unchanged."""
    for notch in ('low', 'medium', 'high', 'ultra'):
        assert registry.upsert({'job_id': 'e', 'effort': notch})['effort'] == notch


def test_effort_coerces_unknown_to_default(registry):
    """An unknown notch is coerced to the default, never stored verbatim."""
    assert registry.upsert({'job_id': 'j', 'effort': 'banana'})['effort'] == 'low'


def test_effort_is_case_and_whitespace_tolerant(registry):
    """Notches are normalized by case and surrounding whitespace."""
    assert registry.upsert({'job_id': 'j', 'effort': '  HIGH '})['effort'] == 'high'



def test_remove(registry):
    """remove returns True for an existing id, False otherwise, and drops the record."""
    registry.upsert({'job_id': 'npc'})
    assert registry.remove('npc') is True
    assert registry.get('npc') is None
    assert registry.remove('npc') is False


def test_load_missing_file_returns_empty_no_raise(tmp_path):
    """Missing file is the normal first-boot case: {} with no exception."""
    reg = JobRegistry(tmp_path / 'does-not-exist.json')
    assert reg.load() == {}


def test_load_corrupt_file_returns_empty_no_raise(tmp_path):
    """A half-written / corrupt file degrades to empty rather than raising."""
    path = tmp_path / 'jobs.json'
    path.write_text('{not valid json', encoding='utf-8')
    reg = JobRegistry(path)
    assert reg.load() == {}


def test_load_non_dict_json_returns_empty(tmp_path):
    """A JSON array (wrong top-level shape) is treated as empty, not fatal."""
    path = tmp_path / 'jobs.json'
    path.write_text('[1, 2, 3]', encoding='utf-8')
    reg = JobRegistry(path)
    assert reg.load() == {}


def test_seed_builtins_creates_quick_once(tmp_path):
    """Seeding writes a quick job the first time and is idempotent afterwards."""
    path = tmp_path / 'jobs.json'
    reg = JobRegistry(path)
    reg.seed_builtins()
    quick = reg.get(BUILTIN_QUICK_JOB_ID)
    assert quick is not None
    assert quick['prompt_template'] == '{text}'  # raw text, not a JSON blob of the payload dict
    assert quick['enabled'] is True
    assert quick['effort'] == 'low'   # builtin quick runs at the default notch
    # Disk holds it too, and a second seed does not add a duplicate or clobber.
    assert json.loads(path.read_text(encoding='utf-8'))[BUILTIN_QUICK_JOB_ID]
    reg.upsert({'job_id': BUILTIN_QUICK_JOB_ID, 'system_prompt': 'user-owned'})
    reg.seed_builtins()
    assert reg.get(BUILTIN_QUICK_JOB_ID)['system_prompt'] == 'user-owned'


def test_build_builtin_quick_job_is_fresh_copy():
    """Each call returns an independent dict so mutating one never seeds another."""
    a = build_builtin_quick_job()
    a['system_prompt'] = 'MUTATED'
    assert build_builtin_quick_job()['system_prompt'] != 'MUTATED'


def test_builtin_quick_template_renders_raw_text():
    """The builtin quick template renders a /quick {'text': ...} payload as raw text.

    Regression for M2: the model must receive ``hello``, not the JSON blob
    ``{"text": "hello"}`` that ``{payload}`` would have produced.
    """
    from agent_cascade.job_driver import _render_prompt
    template = build_builtin_quick_job()['prompt_template']
    assert _render_prompt(template, {'text': 'hello'}) == 'hello'


def test_concurrent_upserts_no_lost_write(tmp_path):
    """Concurrent upserts to distinct ids all survive (the lock serializes them)."""
    reg = JobRegistry(tmp_path / 'jobs.json')
    ids = [f'job_{i}' for i in range(32)]
    threads = [threading.Thread(target=lambda jid: reg.upsert({'job_id': jid}), args=(jid,))
               for jid in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stored = JobRegistry(tmp_path / 'jobs.json').load()
    assert set(ids).issubset(stored.keys())


def test_ensure_job_registry_lazy_and_attaches(monkeypatch, tmp_path):
    """First attach creates + seeds the registry on the pool; second call reuses it."""
    import agent_cascade.snapshot as snapshot

    # Point the snapshot dir (and thus jobs.json) at a temp tree.
    monkeypatch.setattr(snapshot, 'get_snapshot_dir', lambda pool: tmp_path / 'snapshots')

    class _Pool:
        pass

    pool = _Pool()
    assert getattr(pool, '_job_registry', None) is None
    reg = _ensure_job_registry(pool)
    assert pool._job_registry is reg
    assert reg.get(BUILTIN_QUICK_JOB_ID) is not None  # seeded on first attach
    assert _ensure_job_registry(pool) is reg          # reused, not rebuilt
