"""BUG_0323 S5: REST /api/stacks surfaces + flag-off gating (BUG_0478 embedded-state model).

Covers (plan §9.5, acceptance #10, test plan #5):
  * GET  /api/stacks                       lists active stack + every stack's embedded state
  * POST /api/stacks/{id}/snapshot         captures a non-destructive fleet snapshot
  * POST /api/stacks/swap                  parks active + activates target (400 on a target
                                           with no snapshot / missing body)
  * DELETE /api/stacks/{id}                deletes a parked stack; 409 on the ACTIVE stack (m4)
  * DELETE /api/stacks/{id}/snapshots/{sid} clears the stack's embedded snapshot state
  * ENABLE_STACK_SWAP off                  every /api/stacks endpoint returns 501 (M1)

BUG_0478: the StackRegistry / on-disk snapshot files / pruning machinery is gone. Each stack
holds AT MOST ONE snapshot — its ROOT session file's embedded ``stack_state`` field — and the
active pointer lives in config/session_state.json. The multi-snapshot pruning tests were
deleted with their subject; the single-state equivalents below replace them.

Reuses the S3/S4 ``PoolDouble`` fleet doubles (``tests/_snapshot_fleet_double``).
"""

import copy
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_cascade import snapshot
from agent_cascade.api_server import build_stacks_router
from agent_cascade.session_file import load_session_file
from agent_cascade.session_state_store import load_active_stack_id, save_active_stack_id
from agent_cascade.snapshot import capture_fleet_snapshot
from tests._snapshot_fleet_double import (
    CAPABLE_CFG,
    PoolDouble,
    ROOT,
    LoggerDouble,
    make_fleet,
    make_instance,
    point_sessions_dir,
    register,
    seed_root_manifest,
    write_jsonl,
)

WORKER = 'coder_worker1'
PARKED = 'coder_parked'
PLAIN = 'coder_plain'
TARGET = 'target'


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Swap is gated OFF by default; enable it for every test (off-path covered separately)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


@pytest.fixture
def pool(tmp_path):
    return PoolDouble(log_dir=tmp_path)


def _make_app(p):
    """Minimal app carrying ONLY the /api/stacks router (isolation, no create_app startup)."""
    app = FastAPI()
    app.include_router(build_stacks_router(p))
    return TestClient(app, raise_server_exceptions=False)


def _logger_for(path):
    return LoggerDouble(str(path))


def _write_source_logs(tmp_path):
    for name, fname in [(ROOT, 'maine.jsonl'), (WORKER, 'worker.jsonl'),
                        (PARKED, 'parked.jsonl'), (PLAIN, 'plain.jsonl')]:
        write_jsonl(tmp_path / fname, name, 4)


def _build_active_source(tmp_path, monkeypatch):
    """Pool + seeded ROOT manifest + disk active pointer for an active source fleet."""
    p = PoolDouble(log_dir=tmp_path)
    make_fleet(p, tmp_path, monkeypatch, streaming_names=())   # no streaming -> kv None
    _write_source_logs(tmp_path)
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl')
    save_active_stack_id(ROOT)
    return p


def _make_target(tmp_path, monkeypatch, *, stack_id=TARGET, stamp_kv=False,
                 unsaved_names=()):
    """Build an independent parked-target stack and embed its captured envelope as the
    TARGET ROOT manifest's ``stack_state`` (the BUG_0478 persistence surface).

    ``stamp_kv=True`` stamps saved-KV blocks onto each captured instance first, so
    KV-lifecycle invariants are exercised on a NON-vacuous, KV-bearing state.
    ``unsaved_names`` marks those instances' KV as ``saved:false``.
    Returns ``(snapshot_id, manifest_path)``.
    """
    tdir = tmp_path / 'target'
    tdir.mkdir(parents=True, exist_ok=True)
    tp = PoolDouble(log_dir=tdir)
    a = make_instance('target_a', agent_class='orchestrator', depth=0, cfg=None)
    b = make_instance('target_b', parent='target_a', depth=1, cfg=None)
    for inst in (a, b):
        register(tp, inst)
    tp.instance_loggers = {
        'target_a': _logger_for(tdir / 'a.jsonl'),
        'target_b': _logger_for(tdir / 'b.jsonl'),
    }
    write_jsonl(tdir / 'a.jsonl', 'target_a', 3)
    write_jsonl(tdir / 'b.jsonl', 'target_b', 2)
    env = capture_fleet_snapshot(tp, stack_id=stack_id, kv_saver=None)
    if stamp_kv:
        for name, inst in env.instances.items():
            kv = copy.deepcopy(_saved_kv(name))
            if name in unsaved_names:
                kv['saved'] = False
            inst.kv = kv
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    manifest = seed_root_manifest(sessions_dir, session_id=f'target_root_{stack_id}',
                                  instance_name=stack_id,
                                  active_log_path=tdir / 'a.jsonl',
                                  stack_state=env.to_dict())
    return env.snapshot_id, manifest


def _saved_kv(label):
    """A saved-KV block matching what capture stores (KV-bearing shape for the never-touched tests)."""
    return {
        'capable': True, 'saved': True, 'reason': None, 'label': label,
        'session_digest': 'd', 'session_digest_endpoint': ('http://x/v1', 'm'),
        'endpoint_cfg': {'api_base': CAPABLE_CFG['api_base'], 'model': CAPABLE_CFG['model']},
    }


# ── REST surfaces ───────────────────────────────────────────────────────────

def test_stacks_rest_endpoints(tmp_path, monkeypatch):
    """GET list, POST snapshot, POST swap (happy) and swap-with-bad-target (400)."""
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)
    p = _build_active_source(tmp_path, monkeypatch)
    _make_target(tmp_path, monkeypatch)
    client = _make_app(p)

    # GET — active stack + both stacks present, ROOT active.
    r = client.get('/api/stacks')
    assert r.status_code == 200
    body = r.json()
    assert body['active_stack_id'] == ROOT
    assert set(body['stacks']) == {ROOT, TARGET}

    # POST snapshot on the active stack — non-destructive, embeds one snapshot state.
    r = client.post(f'/api/stacks/{ROOT}/snapshot')
    assert r.status_code == 200
    snap = r.json()
    assert snap['stack_id'] == ROOT and snap['snapshot_id']
    after = client.get('/api/stacks').json()['stacks'][ROOT]
    assert after == [snap['snapshot_id']]          # single-state model: exactly one entry
    # Non-destructive: the live fleet is untouched.
    assert set(p.instances) == {ROOT, WORKER, PARKED, PLAIN}

    # POST swap with a never-registered target -> 400 (ValueError, active untouched).
    r = client.post('/api/stacks/swap', json={'target_stack_id': 'nope'})
    assert r.status_code == 400
    assert load_active_stack_id() == ROOT

    # POST swap to the registered target -> 200, active re-points to TARGET.
    r = client.post('/api/stacks/swap', json={'target_stack_id': TARGET})
    assert r.status_code == 200
    assert r.json()['active_stack_id'] == TARGET
    assert load_active_stack_id() == TARGET


def test_swap_missing_target_stack_id_rejected(tmp_path, monkeypatch):
    """POST /api/stacks/swap without a usable target_stack_id -> 400 before any parking."""
    p = _build_active_source(tmp_path, monkeypatch)
    client = _make_app(p)
    r = client.post('/api/stacks/swap', json={})
    assert r.status_code == 400
    assert load_active_stack_id() == ROOT  # nothing happened


def test_delete_active_stack_rejected(tmp_path, monkeypatch):
    """DELETE the ACTIVE stack -> 409 (m4); DELETE a parked stack -> 200 and its manifest vanishes."""
    p = _build_active_source(tmp_path, monkeypatch)
    _sid, manifest = _make_target(tmp_path, monkeypatch)
    client = _make_app(p)

    # Active stack delete is refused.
    r = client.delete(f'/api/stacks/{ROOT}')
    assert r.status_code == 409
    assert load_active_stack_id() == ROOT  # pointer untouched

    # Parked stack delete succeeds and removes its ROOT manifest (the embedded state).
    assert manifest.exists()
    r = client.delete(f'/api/stacks/{TARGET}')
    assert r.status_code == 200
    assert r.json()['removed_snapshots'] == 1
    assert not manifest.exists()  # manifest actually deleted


# ── KV lifecycle (the stack code never orchestrates KV deletion) ────────────

def test_delete_stack_never_deletes_any_kv(tmp_path, monkeypatch):
    """Deleting a parked stack never calls state_ops.delete_state — delete_stack removes
    only the ROOT manifest. KV is never touched regardless of any shared-label layout
    (KV is a cache; the JSONL log is the source of truth)."""
    p = _build_active_source(tmp_path, monkeypatch)  # active = ROOT

    calls = []
    monkeypatch.setattr('agent_cascade.state_ops.delete_state',
                        lambda api_base, model, label: calls.append((api_base, model, label)),
                        raising=False)

    # Stack to delete (TARGET) carries KV-bearing embedded state saving BOTH shared labels.
    _a_sid, a_manifest = _make_target(tmp_path, monkeypatch, stack_id=TARGET, stamp_kv=True)
    # Surviving stack (PARKED) saves target_a only (target_b unsaved) — shared/unreferenced
    # KV is never touched either way.
    _b_sid, b_manifest = _make_target(
        tmp_path, monkeypatch, stack_id=PARKED, stamp_kv=True, unsaved_names=('target_b',))

    result = snapshot.delete_stack(p, TARGET)
    assert result == {'stack_id': TARGET, 'removed_snapshots': 1}
    assert not a_manifest.exists()
    assert b_manifest.exists()

    # Nothing is deleted: delete_stack only removes the manifest, never KV.
    assert calls == []


# ── Flag-off gating (M1) ────────────────────────────────────────────────────

def test_flag_off_all_endpoints_501(tmp_path, monkeypatch):
    """With ENABLE_STACK_SWAP off, every /api/stacks endpoint returns 501 and the pool is untouched."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    p = _build_active_source(tmp_path, monkeypatch)
    client = _make_app(p)
    assert client.get('/api/stacks').status_code == 501
    assert client.post('/api/stacks/swap', json={'target_stack_id': 'x'}).status_code == 501
    assert client.post(f'/api/stacks/{ROOT}/snapshot').status_code == 501
    assert client.delete(f'/api/stacks/{ROOT}').status_code == 501
    # Off-path: pool untouched, active stack unchanged.
    assert set(p.instances) == {ROOT, WORKER, PARKED, PLAIN}
    assert load_active_stack_id() == ROOT


# ── BUG_0345 S6 additions (plan §13.2) ──────────────────────────────────────

def test_stacks_list_carries_details_and_enabled(tmp_path, monkeypatch):
    """GET /api/stacks exposes ``details`` (per-stack display/count/instances) and
    ``enabled`` (the feature gate) so the UI renders without a second round-trip."""
    p = _build_active_source(tmp_path, monkeypatch)
    sid, _manifest = _make_target(tmp_path, monkeypatch)
    client = _make_app(p)

    body = client.get('/api/stacks').json()
    assert body['enabled'] is True                       # gate on for this suite
    assert 'details' in body, "GET /api/stacks must carry a 'details' map"
    assert ROOT in body['details'] and TARGET in body['details']

    target_details = body['details'][TARGET]
    for field in ('display_name', 'instance_count', 'latest_snapshot_at', 'snapshots'):
        assert field in target_details, f"target details missing {field!r}"
    sids = [s['snapshot_id'] for s in target_details['snapshots']]
    assert sid in sids, 'listed snapshot id must match the embedded snapshot'
    for entry in target_details['snapshots']:
        for field in ('snapshot_id', 'created_at', 'trigger', 'caption'):
            assert field in entry, f"snapshot detail missing {field!r}"


def test_swap_by_target_snapshot_id(tmp_path, monkeypatch):
    """POST /api/stacks/swap honours ``target_snapshot_id`` and rejects a mismatching
    snapshot id WITHOUT parking (single-state model: the embedded snapshot_id must match)."""
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)
    p = _build_active_source(tmp_path, monkeypatch)
    sid, _manifest = _make_target(tmp_path, monkeypatch)
    client = _make_app(p)

    # Negative FIRST (TARGET still parked): a snapshot id that does not match the embedded
    # state is rejected (ValueError -> 400) and the active stack is untouched
    # (pre-validation precedes parking, M2 all-or-nothing). Must precede the real swap:
    # once TARGET is active the self-swap guard short-circuits to a 200 no-op.
    bad = client.post('/api/stacks/swap',
                      json={'target_stack_id': TARGET, 'target_snapshot_id': 'no-such-sid'})
    assert bad.status_code >= 400, bad.text
    assert load_active_stack_id() == ROOT          # parked, not activated

    # Positive: swap with the embedded snapshot id explicitly -> active re-points to TARGET.
    r = client.post('/api/stacks/swap',
                    json={'target_stack_id': TARGET, 'target_snapshot_id': sid})
    assert r.status_code == 200, r.text
    assert r.json()['active_stack_id'] == TARGET
    assert load_active_stack_id() == TARGET


def test_delete_snapshot_clears_embedded_state(tmp_path, monkeypatch):
    """DELETE /api/stacks/{stack}/snapshots/{sid} clears the stack's single embedded
    snapshot state (single-state model); an unknown snapshot id returns 404."""
    p = _build_active_source(tmp_path, monkeypatch)
    sid, manifest = _make_target(tmp_path, monkeypatch)
    client = _make_app(p)

    assert load_session_file(manifest).stack_state['snapshot_id'] == sid

    r = client.delete(f'/api/stacks/{TARGET}/snapshots/{sid}')
    assert r.status_code == 200, r.text
    body = r.json()
    assert body['snapshot_id'] == sid and body['removed_stack'] is True
    # The manifest survives but its embedded state is cleared -> stack unlisted.
    assert load_session_file(manifest).stack_state == {}
    assert TARGET not in client.get('/api/stacks').json()['stacks']

    # Unknown snapshot id on a stack with no embedded state -> 404 (ValueError in the router).
    assert load_active_stack_id() == ROOT
    r = client.delete(f'/api/stacks/{ROOT}/snapshots/no-such-sid')
    assert r.status_code == 404, r.text


def test_flag_off_delete_snapshot_501(tmp_path, monkeypatch):
    """With ENABLE_STACK_SWAP off, the per-snapshot DELETE route also returns 501 (M1)."""
    # Build/register with the gate ON (capture_fleet_snapshot is a no-op when the gate is
    # off), THEN flip the flag off so the route is gated.
    p = _build_active_source(tmp_path, monkeypatch)
    sid, _manifest = _make_target(tmp_path, monkeypatch)
    client = _make_app(p)
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)

    assert client.delete(f'/api/stacks/{TARGET}/snapshots/{sid}').status_code == 501
    assert snapshot.list_stacks(p)['stacks'][TARGET] == [sid]   # off-path: nothing removed
