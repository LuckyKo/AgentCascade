"""BUG_0539: boot restore must resolve the NEWEST embedded ``stack_state`` of a stack.

A root log rotates, minting a fresh session manifest, while older manifests keep their
old embedded ``stack_state``. Log retention/rotation then deletes the logs those older
captures reference. The resolver used to return the FIRST matching manifest in sorted
filename order — which is the OLDEST one — so a stale capture shadowed the newest, the
boot repair refused it (``identity``/``log`` are non-repairable) and boot fell back to
legacy root-only log replay, silently losing every idle agent instance (BUG_0539).

``stack_state.created_at`` is the capture's wall-clock stamp, so the newest capture is
the only safe restore target; older manifests are history, not fallbacks.
"""

import copy

import pytest

from agent_cascade import snapshot
from agent_cascade.session_state_store import save_active_stack_id
from agent_cascade.snapshot import (
    _envelope_from_stack_state,
    capture_fleet_snapshot,
    load_boot_stack,
    repair_snapshot,
)
from tests._snapshot_fleet_double import (
    ROOT,
    PoolDouble,
    make_fleet,
    point_sessions_dir,
    seed_root_manifest,
    write_jsonl,
)

STALE_SESSION_ID = 'orchestrator_Maine_20261204_090000000000'
FRESH_SESSION_ID = 'orchestrator_Maine_20261211_100000000000'


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Stack swap is gated OFF by default; the boot resolver only matters when ON."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


def _saver(inst, kv_cfg):
    """KV-less capture double (control-plane only, matches the other suites)."""
    return None


def _active_fleet(tmp_path, monkeypatch):
    """A pool with real logs + an embedded stack_state captured for ``ROOT``."""
    p = PoolDouble(log_dir=tmp_path)
    make_fleet(p, tmp_path, monkeypatch, streaming_names=())
    for fname, name in [('maine.jsonl', ROOT), ('worker.jsonl', 'coder_worker1'),
                        ('parked.jsonl', 'coder_parked'), ('plain.jsonl', 'coder_plain')]:
        write_jsonl(tmp_path / fname, name, 3)
    point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    env = capture_fleet_snapshot(p, stack_id=ROOT, kv_saver=_saver)
    save_active_stack_id(ROOT)
    return p, env


def test_boot_restore_uses_newest_embedded_stack_state(tmp_path, monkeypatch):
    """A stale manifest (logs rotated away) must not shadow the newest capture.

    Seeds the OLD name first so sorted-filename order prefers it, exactly like the live
    incident (``orchestrator_Maine_20261204...`` ahead of ``..._20261211...``).
    """
    p, env = _active_fleet(tmp_path, monkeypatch)
    sessions_dir = tmp_path / 'sessions'

    stale = copy.deepcopy(env.to_dict())
    stale['created_at'] = env.created_at - 1000.0
    stale['snapshot_id'] = 'stale-capture'
    # The old capture references a log that rotation/retention removed.
    stale['instances']['coder_plain']['log']['path'] = str(tmp_path / 'rotated_away.jsonl')
    seed_root_manifest(sessions_dir, session_id=STALE_SESSION_ID, instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl', stack_state=stale)
    seed_root_manifest(sessions_dir, session_id=FRESH_SESSION_ID, instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl', stack_state=env.to_dict())

    # Non-vacuity: the stale capture alone is exactly what the boot repair refuses.
    assert repair_snapshot(_envelope_from_stack_state(stale)) is None

    path, sf = snapshot._find_root_session_for_stack(p, ROOT)
    assert path is not None and path.name == f'{FRESH_SESSION_ID}.session.json'
    assert sf.stack_state['snapshot_id'] == env.snapshot_id

    restored = load_boot_stack(p)
    assert restored is not None, 'boot fell back to legacy replay despite a valid capture'
    assert restored.snapshot_id == env.snapshot_id
    assert set(restored.instances) == set(env.instances)


def test_newest_capture_wins_even_when_older_capture_is_valid(tmp_path, monkeypatch):
    """Ordering is by capture time, not by (repaired) validity: newest is the truth."""
    p, env = _active_fleet(tmp_path, monkeypatch)
    sessions_dir = tmp_path / 'sessions'

    older = copy.deepcopy(env.to_dict())
    older['created_at'] = env.created_at - 500.0
    older['snapshot_id'] = 'older-capture'
    seed_root_manifest(sessions_dir, session_id=STALE_SESSION_ID, instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl', stack_state=older)
    seed_root_manifest(sessions_dir, session_id=FRESH_SESSION_ID, instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl', stack_state=env.to_dict())

    path, _sf = snapshot._find_root_session_for_stack(p, ROOT)
    assert path is not None and path.name == f'{FRESH_SESSION_ID}.session.json'


def test_instance_name_fallback_picks_newest_created_at(tmp_path, monkeypatch):
    """A freshly minted root manifest (no ``stack_state`` yet) still resolves by name.

    Sorted-filename order prefers the older entry, so the fallback must compare
    ``created_at`` itself, not rely on directory order.
    """
    p, _env = _active_fleet(tmp_path, monkeypatch)
    sessions_dir = tmp_path / 'sessions'
    seed_root_manifest(sessions_dir, session_id='a_old_root_only', instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl',
                       created_at='2026-12-04T09:00:00')
    seed_root_manifest(sessions_dir, session_id='z_new_root_only', instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl',
                       created_at='2026-12-11T10:00:00')

    path, sf = snapshot._find_root_session_for_stack(p, ROOT)
    assert path is not None and path.name == 'z_new_root_only.session.json'
    assert sf is not None and sf.instance_name == ROOT
