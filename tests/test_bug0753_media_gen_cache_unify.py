"""Tests for the unified media_gen settings cache.

media_gen settings are read through exactly ONE cache, owned by
``agent_cascade.media_gen_config``; ``tools.media_gen`` exposes thin delegators
only (stable patch seams for the tool's own tests). These tests pin the
invariants that make the unification safe:

- a store save is visible on the very next read (no TTL wait);
- the tool read path shares the store cache (one disk read, not two caches);
- one invalidation per save (no double bust);
- concurrent saves and reads never deadlock (pool -> cache lock order).
"""
import json
import threading
import time

import pytest

from agent_cascade import media_gen_config
from agent_cascade.tools.media_gen import (
    _get_media_gen_config,
    _invalidate_media_gen_config,
)


@pytest.fixture(autouse=True)
def _bust_config_cache():
    """Keep the unified settings cache clean before and after every test."""
    _invalidate_media_gen_config()
    yield
    _invalidate_media_gen_config()


SAMPLE = {
    'timeout': 120,
    'comfyui': {'url': 'http://seed:1'},
    'sdcpp': {'binary': 'seed-bin'},
}


def _count_store_reads(monkeypatch):
    """Wrap the locked store read with a counter; return the list of call sites."""
    calls = []
    orig = media_gen_config._get_for_file_locked

    def _counted(pool_file):
        calls.append(pool_file)
        return orig(pool_file)

    monkeypatch.setattr(media_gen_config, '_get_for_file_locked', _counted)
    return calls


def test_tool_read_shares_the_store_cache(monkeypatch):
    """One cache: after the store read fills it, the tool delegator must not
    read the disk again (this fails if a second cache is reintroduced in the
    tool module, whose first read would miss and hit the store a second time)."""
    calls = _count_store_reads(monkeypatch)
    media_gen_config.save_media_gen_config(SAMPLE)
    media_gen_config.get_media_gen_config()      # miss -> repopulates the single cache
    tools_read = _get_media_gen_config()         # must hit the same cache
    assert tools_read == SAMPLE
    assert len(calls) == 1, f'expected one store read, got {len(calls)}'


def test_save_visible_without_ttl_wait():
    """The very next read after a save must see the new value — the TTL window
    may not delay intra-process visibility."""
    media_gen_config.save_media_gen_config(SAMPLE)
    assert _get_media_gen_config() == SAMPLE
    updated = dict(SAMPLE, timeout=42)
    media_gen_config.save_media_gen_config(updated)
    assert _get_media_gen_config() == updated


def test_cache_expiry_uses_ttl_knob(monkeypatch):
    """Without a save, a fresh cache answer survives until the documented TTL
    would have expired — proves the TTL path is live, not always-reread."""
    media_gen_config.save_media_gen_config(SAMPLE)
    calls = _count_store_reads(monkeypatch)
    assert _get_media_gen_config() == SAMPLE     # miss
    assert len(calls) == 1
    assert _get_media_gen_config() == SAMPLE     # hit
    assert len(calls) == 1
    # Age the entry past the TTL directly (no sleeping): the next read is a miss.
    with media_gen_config._config_cache_lock:
        media_gen_config._config_cache['ts'] -= media_gen_config._CONFIG_TTL + 1
    assert _get_media_gen_config() == SAMPLE     # miss after expiry
    assert len(calls) == 2


def test_cached_copy_is_isolated():
    """A caller mutating the returned dict must not poison the cache."""
    media_gen_config.save_media_gen_config(SAMPLE)
    first = _get_media_gen_config()
    first['timeout'] = 999
    first['comfyui']['url'] = 'http://mutated:1'
    assert _get_media_gen_config() == SAMPLE


def test_config_dir_redirect_bypasses_stale_entry(monkeypatch, tmp_path):
    """The cache key includes the resolved store path, so redirecting the config
    dir mid-process (tests, AGENT_CASCADE_CONFIG_DIR) never serves the old dir."""
    media_gen_config.save_media_gen_config(SAMPLE)
    assert _get_media_gen_config() == SAMPLE
    other = tmp_path / 'other_cfg'
    other.mkdir()
    (other / media_gen_config.pool_settings_path().name).write_text(
        json.dumps({'media_gen': {'timeout': 7}}), encoding='utf-8')
    monkeypatch.setenv('AGENT_CASCADE_TEST_CONFIG_DIR', str(other))
    assert _get_media_gen_config() == {'timeout': 7}


def test_save_invalidates_exactly_once(monkeypatch):
    """Single invalidation per save — the double bust (store write plus an
    explicit route-side call) must not come back."""
    calls = []
    orig = media_gen_config.invalidate_media_gen_config

    def _spy(*args, **kwargs):
        calls.append(1)
        return orig(*args, **kwargs)

    monkeypatch.setattr(media_gen_config, 'invalidate_media_gen_config', _spy)
    media_gen_config.save_media_gen_config(SAMPLE)
    assert len(calls) == 1, f'expected exactly one invalidation, got {len(calls)}'


def test_rest_post_invalidates_once_and_tool_sees_it(monkeypatch):
    """REST merge-preserve save: exactly one invalidation, and the tool read
    path reflects the merge immediately."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent_cascade.api_server import build_media_gen_router

    media_gen_config.save_media_gen_config(SAMPLE)
    calls = []
    orig = media_gen_config.invalidate_media_gen_config

    def _spy(*args, **kwargs):
        calls.append(1)
        return orig(*args, **kwargs)

    monkeypatch.setattr(media_gen_config, 'invalidate_media_gen_config', _spy)
    app = FastAPI()
    app.include_router(build_media_gen_router())
    with TestClient(app) as client:
        resp = client.post('/api/media_gen', json={'timeout': 333})
    assert resp.status_code == 200
    assert len(calls) == 1, f'expected exactly one invalidation, got {len(calls)}'
    merged = _get_media_gen_config()
    assert merged['timeout'] == 333              # posted field applied
    assert merged['sdcpp'] == SAMPLE['sdcpp']    # omitted block preserved


def test_concurrent_save_during_store_read_is_not_overwritten(monkeypatch):
    """The stale-repopulate guard: if a save lands while a reader is mid store
    read, the reader's older snapshot must NOT repopulate the cache (otherwise
    the saved value would be invisible until the TTL expires)."""
    orig = media_gen_config._get_for_file_locked
    injected = {'done': False}

    def _racy(pool_file):
        value = orig(pool_file)            # snapshot BEFORE the competing save
        if not injected['done']:
            injected['done'] = True
            media_gen_config.save_media_gen_config({'timeout': 77})  # wins the race
        return value                       # reader now holds a superseded value

    monkeypatch.setattr(media_gen_config, '_get_for_file_locked', _racy)
    media_gen_config.save_media_gen_config(SAMPLE)
    _invalidate_media_gen_config()
    media_gen_config.get_media_gen_config()          # triggers _racy
    after = _get_media_gen_config()
    assert after == {'timeout': 77}, f'pre-save snapshot poisoned the cache: {after}'


def test_concurrent_saves_and_reads_do_not_deadlock():
    """Guard the pool -> cache lock order: readers (tool path) and writers
    (store saves) on many threads must all finish within a bounded wait."""
    stop = threading.Event()
    errors = []

    def _reader():
        try:
            while not stop.is_set():
                _get_media_gen_config()
        except Exception as exc:
            errors.append(exc)

    def _writer(idx):
        try:
            while not stop.is_set():
                media_gen_config.save_media_gen_config(
                    {'timeout': idx, 'comfyui': {'url': f'http://w{idx}:1'}})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_reader) for _ in range(8)]
    threads += [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    stop.set()
    for t in threads:
        t.join(timeout=10)
    alive = [t.name for t in threads if t.is_alive()]
    assert not alive, f'threads hung (lock-order deadlock?): {alive}'
    assert not errors, f'reader/writer errors: {errors!r}'
    assert _get_media_gen_config().get('timeout') in range(4)
