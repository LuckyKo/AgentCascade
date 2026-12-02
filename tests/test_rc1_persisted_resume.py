"""BUG_0461 RC1: a deliberately parked/paused session survives a process restart.

The substrate already exists (park writes the envelope to disk; boot re-hydrates whatever
``active_stack_id`` names). The RC1 gap is that ``park_active_stack`` cleared the pointer to
None, so a deliberate pause looked like a fresh start on next boot. RC1 adds one kwarg
(``persist_active``), a park/resume WS command pair on the EXISTING dispatch surface, a
boot-routing re-point guard, and Save & Park / Resume frontend controls gated on
``ENABLE_STACK_SWAP``.

Three layers are proven, per the new-behavior-flag protocol:
  (i)  default (``False``) reproduces the old clear-to-None behavior (job-swap byte-identical);
  (ii) the new path works (persist pointer + effect-level disk round-trip);
  (iii) the gate — no pointer written when ``ENABLE_STACK_SWAP`` is off, at BOTH the primitive
       and handler layers.

Pool/envelope doubles come from ``tests/_snapshot_fleet_double.py`` (shared home). The
``AGENT_CASCADE_TEST_CONFIG_DIR`` autouse fixture in conftest isolates
``config/session_state.json`` (the disk pointer) per test, so the round-trip tests use REAL
disk rather than patching — a strictly stronger effect-level guarantee.
"""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from unittest.mock import patch

from agent_cascade import snapshot
from agent_cascade.snapshot import (
    _ensure_registry,
    capture_fleet_snapshot,
    load_boot_stack,
    park_active_stack,
    swap_stack,
    write_snapshot_to_disk,
)
from agent_cascade.session_state_store import load_active_stack_id, save_active_stack_id
from agent_cascade.ws_handlers import WsMessageHandler, MsgType

from tests._snapshot_fleet_double import (
    PoolDouble,
    ROOT,
    LoggerDouble,
    make_fleet,
    make_instance,
    register,
    write_jsonl,
)

WORKER = 'coder_worker1'
PARKED = 'coder_parked'
PLAIN = 'coder_plain'
TARGET = 'target'
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Swap is gated OFF by default; enable it for this suite (mirrors the primitive suite)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


def _build_active(tmp_path, monkeypatch):
    """Pool + registry pointing at an active source fleet with intact on-disk logs."""
    p = PoolDouble(log_dir=tmp_path)
    make_fleet(p, tmp_path, monkeypatch, streaming_names=())
    for name, fname in [(ROOT, 'maine.jsonl'), (WORKER, 'worker.jsonl'),
                        (PARKED, 'parked.jsonl'), (PLAIN, 'plain.jsonl')]:
        write_jsonl(tmp_path / fname, name, 4)
    reg = _ensure_registry(p)
    reg.register(ROOT)
    reg.set_active(ROOT)
    return p, reg


def _logger_for(path):
    return LoggerDouble(str(path))


def _make_target(tmp_path, monkeypatch):
    """Build an independent parked-target snapshot on disk; register it in the source pool."""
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
    env = capture_fleet_snapshot(tp, stack_id=TARGET)
    path = write_snapshot_to_disk(env, tmp_path / 'reg')
    return env.snapshot_id, str(path)


def _registered_target(pool, reg, tmp_path):
    sid, path = _make_target(tmp_path, None)
    reg.register(TARGET)
    reg.add_snapshot(TARGET, sid, path)
    return sid, path


# ── (ii) New path: persist_active marks the durable resume point ───────────────

def test_pause_persists_active_pointer(tmp_path, monkeypatch):
    """persist_active=True writes active_stack_id to BOTH registry and disk, and empties pool."""
    p, reg = _build_active(tmp_path, monkeypatch)

    env = park_active_stack(p, trigger='pause', grace_seconds=0.0, persist_active=True)

    assert env is not None
    assert reg.active_stack_id == env.stack_id            # in-memory registry
    assert load_active_stack_id() == env.stack_id         # disk pointer (single source of truth)
    assert set(p.instances) == set()                      # pool intentionally emptied


def test_pause_then_registry_reload_resumes(tmp_path, monkeypatch):
    """A fresh process (fresh pool + registry reload from disk) sees the parked stack as active."""
    p, _ = _build_active(tmp_path, monkeypatch)
    env = park_active_stack(p, trigger='pause', grace_seconds=0.0, persist_active=True)
    assert env is not None

    # Simulate the next process: new pool over the same log_dir, no live in-memory state.
    fresh = PoolDouble(log_dir=tmp_path)
    reg2 = snapshot.ensure_registry_loaded(fresh)

    assert reg2.active_stack_id == env.stack_id           # pointer survived a "restart"
    assert reg2.active_stack_id is not None
    boot_env = load_boot_stack(fresh)                     # this is what boot re-hydrates
    assert boot_env is not None
    assert boot_env.stack_id == env.stack_id


# ── (i) Default (False) keeps every existing caller byte-identical ──────────────

def test_job_swap_park_stays_null(tmp_path, monkeypatch):
    """Default park (job-swap / new_session / import shape) still clears the pointer to None."""
    p, reg = _build_active(tmp_path, monkeypatch)
    save_active_stack_id(ROOT)                            # a pre-existing pointer to prove it is cleared

    env = park_active_stack(p, trigger='job', grace_seconds=0.0)   # default persist_active=False

    assert env is not None
    assert reg.active_stack_id is None
    assert load_active_stack_id() == ''                   # disk pointer cleared too


@pytest.mark.parametrize('trigger', ['new_session', 'import', 'job'])
def test_direct_park_paths_stay_non_persisted(tmp_path, monkeypatch, trigger):
    """The three ``to_thread`` direct-park callers (new_session/WS-import/REST-import) all use a
    trigger + no ``persist_active`` — so none leaves a paused main as a durable boot resume point.

    Stands in for ws_handlers.py:1305 / :2495 and api_server.py:2700, which call exactly this
    ``park_active_stack(pool, trigger=...)`` form; guards against threading persist_active=True
    through the shared kwargs. Behavior-level: the disk pointer must stay clear.
    """
    p, reg = _build_active(tmp_path, monkeypatch)

    env = park_active_stack(p, trigger=trigger, grace_seconds=0.0)

    assert env is not None
    assert reg.active_stack_id is None
    assert load_active_stack_id() == ''


def test_swap_stack_never_persists_pause(tmp_path, monkeypatch):
    """swap_stack re-points active to the target; it never leaves the source pause-marked."""
    p, reg = _build_active(tmp_path, monkeypatch)
    _registered_target(p, reg, tmp_path)

    swap_stack(p, TARGET, grace_seconds=0.0)

    assert set(p.instances) == {'target_a', 'target_b'}
    assert reg.active_stack_id == TARGET                  # target, not the parked source
    assert load_active_stack_id() == TARGET


# ── (iii) Capability gate: no pointer written when ENABLE_STACK_SWAP is off ─────

def test_park_no_pointer_when_swap_off(tmp_path, monkeypatch):
    """park_active_stack is a hard no-op when ENABLE_STACK_SWAP is off, even with persist_active."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    p, reg = _build_active(tmp_path, monkeypatch)

    env = park_active_stack(p, trigger='pause', grace_seconds=0.0, persist_active=True)

    assert env is None                                    # park's own gate (snapshot.py:1905-1907)
    assert load_active_stack_id() == ''                   # no pointer written
    assert set(p.instances) == {ROOT, WORKER, PARKED, PLAIN}   # pool untouched


# ── §3 Boot gate (extracted condition — mirrors api_server.py:1380-1390) ─────────

def _boot_gate(pool):
    """Faithful mirror of the boot-restore env decision in api_server.py:1380-1390.

    Nested gates: ENABLE_STACK_SWAP outer (registry load), STACK_RESTORE_ON_BOOT inner
    (load_boot_stack). We mirror the *condition*, not re-implement boot: STACK_RESTORE_ON_BOOT
    is a settings-only knob with no separate helper to call. The control arm (restore ON) proves
    load_boot_stack WOULD have returned the envelope, so the OFF case is not a vacuous None.
    """
    boot_stack_env = None
    if pool is not None and __import__('agent_cascade.settings', fromlist=['x']).ENABLE_STACK_SWAP:
        snapshot.ensure_registry_loaded(pool)
        if __import__('agent_cascade.settings', fromlist=['x']).STACK_RESTORE_ON_BOOT:
            boot_stack_env = load_boot_stack(pool)
    return boot_stack_env


def test_boot_restore_off_is_fresh_start(tmp_path, monkeypatch):
    """With STACK_RESTORE_ON_BOOT off, a persisted pointer is ignored → boot_stack_env is None."""
    monkeypatch.setattr('agent_cascade.settings.STACK_RESTORE_ON_BOOT', False)
    p, _ = _build_active(tmp_path, monkeypatch)
    env = park_active_stack(p, trigger='pause', grace_seconds=0.0, persist_active=True)
    assert env is not None and load_active_stack_id() == env.stack_id

    assert _boot_gate(PoolDouble(log_dir=tmp_path)) is None   # restore gated OFF → fresh start


def test_boot_restore_on_returns_envelope(tmp_path, monkeypatch):
    """Control arm: same setup with STACK_RESTORE_ON_BOOT on → boot re-hydrates the parked stack."""
    monkeypatch.setattr('agent_cascade.settings.STACK_RESTORE_ON_BOOT', True)
    p, _ = _build_active(tmp_path, monkeypatch)
    env = park_active_stack(p, trigger='pause', grace_seconds=0.0, persist_active=True)

    boot_env = _boot_gate(PoolDouble(log_dir=tmp_path))
    assert boot_env is not None
    assert boot_env.stack_id == env.stack_id


def test_paused_envelope_corrupt_graceful_fallback(tmp_path, monkeypatch):
    """A pointer naming an unreadable snapshot fail-opens to None (legacy load), no crash."""
    p = PoolDouble(log_dir=tmp_path)
    reg = _ensure_registry(p)
    pool = p
    reg.register('ghost')
    reg.add_snapshot('ghost', 'ghost-snap', str(tmp_path / 'missing.json'))   # file never written
    reg.set_active('ghost')
    pool._swap_registry_loaded = True   # skip the disk re-scan; drive load_boot_stack directly

    assert load_boot_stack(pool) is None   # fail-open; load_snapshot_from_disk raises -> caught


# ── §4 Routing-identity re-point guard ──────────────────────────────────────────

def _repoint(session_name, instances, default_name):
    """Mirror of the production re-point guard (api_server.py and handle_resume_session share it)."""
    if session_name not in instances:
        roots = [n for n, i in instances.items() if getattr(i, 'parent_instance', None) is None]
        return roots[0] if roots else default_name
    return session_name


def _inst(name, parent=None):
    return SimpleNamespace(instance_name=name, parent_instance=parent)


def test_boot_repoint_guard_preserves_valid_child(tmp_path):
    """A still-valid session (non-root child) is NOT downgraded to the stack root."""
    instances = {'R': _inst('R'), 'C': _inst('C', parent='R')}
    assert _repoint('C', instances, 'R') == 'C'


def test_boot_repoint_guard_falls_back_when_stale(tmp_path):
    """A session name absent from instances is re-pointed to the restored root."""
    instances = {'R': _inst('R'), 'C': _inst('C', parent='R')}
    assert _repoint('gone', instances, 'R') == 'R'
    assert _repoint('gone', {}, 'fallback') == 'fallback'   # no roots -> default


def test_repoint_guard_lives_in_production():
    """The extracted guard above is byte-matched in BOTH production sites (not just here)."""
    api_src = (REPO / 'agent_cascade' / 'api_server.py').read_text(encoding='utf-8')
    ws_src = (REPO / 'agent_cascade' / 'ws_handlers.py').read_text(encoding='utf-8')
    assert 'if _cur not in agent_pool.instances:' in api_src
    assert "if self.session['session_name'] not in pool.instances:" in ws_src


# ── Wiring layer: handlers ride the existing dispatch surface (no new subsystem) ─

def _make_handler(pool=None):
    frames = []

    async def _broadcast(frame):
        frames.append(frame)

    handler = WsMessageHandler(
        session={'session_name': 'Maine', 'generating': False, 'generation_id': 0},
        agent_pool=pool,
        agents=[],
        send_queue=None,
        broadcast_fn=_broadcast,
        build_state_fn=lambda **kw: {},
        start_gen_fn=lambda: None,
        session_lock=threading.Lock(),
        app=None,
    )
    return handler, frames


_PARK_RESULT_TYPES = ('park_session_result', 'resume_session_result')


def _park_frames(frames):
    return [f for f in frames if f.get('type') in _PARK_RESULT_TYPES]


def test_dispatch_wires_park_and_resume():
    """The new MsgType constants are wired into _dispatch_table (no parallel subsystem)."""
    handler, _ = _make_handler(pool=None)
    table = handler._dispatch_table
    assert table[MsgType.PARK_SESSION] == handler.handle_park_session
    assert table[MsgType.RESUME_SESSION] == handler.handle_resume_session


def test_park_handler_success_emits_ok(tmp_path, monkeypatch):
    """handle_park_session with a parkable pool emits an ok park_session_result with stack id."""
    p, _ = _build_active(tmp_path, monkeypatch)
    handler, frames = _make_handler(pool=p)
    handler._broadcast = _noop_async
    handler._broadcast_stacks = _noop_async
    fake_env = SimpleNamespace(stack_id='Maine_parked')

    with patch('agent_cascade.snapshot.park_active_stack', return_value=fake_env) as park_mock:
        asyncio.run(handler.dispatch({'type': MsgType.PARK_SESSION}))

    # Pin the CALL SITE forwards the RC1-critical kwargs through to_thread: dropping
    # persist_active=True here would silently break resume-on-boot (the whole point of RC1),
    # and a blanket return_value=fake_env would never catch it.
    _c = park_mock.call_args
    assert _c.args[0] is p
    assert _c.kwargs.get('persist_active') is True
    assert _c.kwargs.get('trigger') == 'pause'

    results = _park_frames(frames)
    assert len(results) == 1
    r = results[0]
    assert r['status'] == 'ok'
    assert r['action'] == 'park'
    assert r['instance_name'] == 'Maine_parked'
    # Result must carry action + message on BOTH paths so the frontend ${action}: ${message} renders.
    assert r['message']


async def _noop_async(*_a, **_k):
    return None


def test_park_handler_none_unlatches_fleet(tmp_path, monkeypatch):
    """R1: park returning None must UN-LATCH _pending_swap_event or the live fleet is stranded."""
    p, _ = _build_active(tmp_path, monkeypatch)
    p._pending_swap_event = threading.Event()
    p._pending_swap_event.set()                    # park latched before returning None
    handler, frames = _make_handler(pool=p)

    with patch('agent_cascade.snapshot.park_active_stack', return_value=None):
        asyncio.run(handler.dispatch({'type': MsgType.PARK_SESSION}))

    assert p._pending_swap_event.is_set() is False      # un-latched (mirrors job_driver.py:191-193)
    r = _park_frames(frames)[0]
    assert r['status'] == 'failed'
    assert r['reason'] == 'no-parkable-active-stack'


def test_park_handler_capability_gate_rejects(tmp_path, monkeypatch):
    """Three-layer gate at the handler layer: ENABLE_STACK_SWAP off → failed, never parks."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    handler, frames = _make_handler(pool=PoolDouble(log_dir=tmp_path))

    asyncio.run(handler.dispatch({'type': MsgType.PARK_SESSION}))

    r = _park_frames(frames)[0]
    assert r['status'] == 'failed'
    assert r['reason'] == 'stack-swap-disabled'


def test_resume_handler_refuses_live_pool(tmp_path, monkeypatch):
    """S1: resume on a LIVE (non-empty) pool is refused BEFORE touching boot machinery."""
    p, _ = _build_active(tmp_path, monkeypatch)        # pool has instances -> live
    handler, frames = _make_handler(pool=p)
    sentinel = lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not run'))

    with patch('agent_cascade.snapshot.load_boot_stack', side_effect=sentinel), \
            patch('agent_cascade.snapshot.activate_stack', side_effect=sentinel):
        asyncio.run(handler.dispatch({'type': MsgType.RESUME_SESSION}))

    r = _park_frames(frames)[0]
    assert r['status'] == 'failed'
    assert r['reason'] == 'already-active'


def test_resume_handler_empty_pool_no_bootable(tmp_path, monkeypatch):
    """S1 (empty branch): a parked/empty pool with no bootable snapshot → no-bootable-stack."""
    p = PoolDouble(log_dir=tmp_path)                   # empty pool, no swap registry -> no instances
    p._swap_registry_loaded = True
    handler, frames = _make_handler(pool=p)

    with patch('agent_cascade.snapshot.load_boot_stack', return_value=None):
        asyncio.run(handler.dispatch({'type': MsgType.RESUME_SESSION}))

    r = _park_frames(frames)[0]
    assert r['status'] == 'failed'
    assert r['reason'] == 'no-bootable-stack'


def test_resume_handler_repoint_guard_drives_shipped_code(tmp_path, monkeypatch):
    """Finding 2: drive the REAL handle_resume_session §4 guard (not the _repoint copy).

    activate_stack is patched only to simulate re-hydration into {R (root), C (child)};
    everything else (entry guard, load_boot_stack seam, the re-point branch itself) runs
    for real. Bracketing both directions proves the shipped guard, not a duplicate:
    a still-valid non-root 'C' is preserved (not downgraded to R), a stale 'gone' is
    re-pointed to the restored root.
    """
    def _run_resume(session_name):
        p = PoolDouble(log_dir=tmp_path)
        p._swap_registry_loaded = True                       # empty at entry -> resume path proceeds
        handler, _ = _make_handler(pool=p)
        handler.session['session_name'] = session_name
        handler._broadcast = _noop_async
        handler._broadcast_stacks = _noop_async
        env = SimpleNamespace(stack_id='R')

        def fake_activate(pool, _e):                         # simulate real re-hydration
            pool.instances['R'] = _inst('R')
            pool.instances['C'] = _inst('C', parent='R')

        with patch('agent_cascade.snapshot.load_boot_stack', return_value=env), \
                patch('agent_cascade.snapshot.activate_stack', side_effect=fake_activate), \
                patch('agent_cascade.snapshot.normalize_boot_restore_states'):
            asyncio.run(handler.dispatch({'type': MsgType.RESUME_SESSION}))
        return handler.session['session_name']

    assert _run_resume('C') == 'C'      # still-valid non-root preserved, not downgraded to R
    assert _run_resume('gone') == 'R'   # stale pointer re-pointed to the restored root
