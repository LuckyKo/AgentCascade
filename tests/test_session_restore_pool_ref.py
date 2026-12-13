"""T1.5 / BUG_0052-sibling regression: a SESSION-RESTORED instance must carry ``_pool_ref``.

Two failure modes guarded here (see plans/t15-security-endpoint-fix_PLAN.md):
  1. ``load_session_from_log`` installed the restored AgentInstance without setting ``_pool_ref``,
     so ``release_slot_permit``'s router recovery returned None and silently skipped the single
     ``_last_released_endpoint`` write + committed/held cleanup — leaving the global marker stale,
     so Tier 1.5 handed the next endpointless agent a foreign model on a shared api_base.

The primary test drives the REAL production path (``SessionIOMixin.load_session_from_log``) with a
minimal pool double; the release test uses a real router + a session-restored holder. Fails pre-fix
(restored ``_pool_ref`` is None), passes post-fix. The shared-base multi-model fixture mirrors
production: LM Studio endpoints all on one api_base, differing only by ``model``.
"""

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cascade.api_router_pkg.normalization import normalize_api_base
from agent_cascade.pool.session_io import SessionIOMixin
from agent_cascade.session_file import SessionFile, load_session_file, write_session_file
from agent_cascade.slot_queue import release_slot_permit
# Reuse the shared isolated router fixture + helper from conftest (no real endpoints, FAST policy).
from tests.conftest import _add_endpoint  # noqa: E402

# ── Shared base for every enabled endpoint — mirrors config/api_endpoints.json where
# multiple endpoints share one api_base and differ only by `model`. ──────────────
SHARED_BASE = 'http://127.0.0.1:1234/v1'
A_NAME, A_MODEL = 'LMS-Agents-A1-35B-MTP', 'Agents-A1-APEX-I-Quality'   # stale marker (top-level)
B_NAME, B_MODEL = 'LMS-27B-3.8-MTP', 'qwen3.8-27b'                       # caller's endpoint

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _repo_root_strays():
    """Return the set of orchestrator_*.jsonl files in the repo root (the leak location).

    PROJECT_ROOT is the AgentCascade repo root (NOT the workspace). A real AgentInstanceLogger
    whose log_dir resolves to the process CWD writes orchestrator_Maine_<ts>.jsonl here.
    """
    import glob
    return set(glob.glob(os.path.join(PROJECT_ROOT, 'orchestrator_*.jsonl')))


@pytest.fixture(autouse=True)
def _no_stray_orchestrator_logs():
    """Regression guard: catch a stray orchestrator_*.jsonl leaking into the repo root if the
    session-restore path (``SessionIOMixin.load_session_from_log``) ever constructs a real
    AgentInstanceLogger with a CWD-resolving log_dir. Snapshots the repo-root globs before/after
    each test so a pre-existing (stale) stray does not false-fail, but a NEW leak does.
    """
    before = _repo_root_strays()
    yield
    new = _repo_root_strays() - before
    assert not new, (
        f"Test leaked {len(new)} new orchestrator log(s) into repo root {PROJECT_ROOT}: "
        f"{sorted(os.path.basename(p) for p in new)}"
    )


class _FakeInstanceLogger:
    """Lightweight stand-in for AgentInstanceLogger so load_session_from_log's post-load logger
    setup constructs NO real logger and writes NO file to CWD.

    The restore path only ever calls ``rewrite_log_with_history`` on the instance and stores it in
    ``_logger._loggers``; it never reads any real attribute. ``copy_session_file`` is intentionally
    NOT provided — it is only reached when the log metadata carries an existing ``current_log_path``,
    which these tests never do.
    """

    def __init__(self, *args, **kwargs):
        pass

    def rewrite_log_with_history(self, *args, **kwargs):
        # No-op: the real method would write the JSONL; we must not touch the filesystem.
        return None


@pytest.fixture(autouse=True)
def _no_real_instance_logger(monkeypatch):
    """Route load_session_from_log's AgentInstanceLogger construction to _FakeInstanceLogger.

    ``load_session_from_log`` imports AgentInstanceLogger function-locally (at call time), so patching
    the module attribute is picked up. Without this, the pool double's log_dir='.' resolves to the
    process CWD (repo root) and a real logger writes a stray orchestrator_Maine_<ts>.jsonl there
    (see _no_stray_orchestrator_logs).
    """
    import agent_cascade.logger.agent_instance_logger as ail
    monkeypatch.setattr(ail, 'AgentInstanceLogger', _FakeInstanceLogger)


class _PoolDouble(SessionIOMixin):
    """A minimal AgentPool double that runs the REAL load_session_from_log.

    A plain-object double (NOT a MagicMock — which auto-creates any attribute and would make the
    absence-guard vacuous). It exposes ONLY the attributes load_session_from_log reads:

      - ``instances``            : registration target + dismissal lookup
      - ``_execution._state_lock``: the lock the install block runs under (RLock)
      - ``_logger``              : a logger double whose _lock/_loggers/close are no-ops
      - ``instance_summaries``   : dict sink for compression summaries

    It carries NO api_router here on purpose — the point of test 1 is that the RESTORED instance's
    ``_pool_ref`` points at THIS pool object (the same `self` load_session_from_log runs on), exactly
    as Change 1 wires it. Test 2 then uses a separate double that ALSO exposes api_router so the full
    release funnel can recover the router end-to-end.
    """

    def __init__(self, api_router=None):
        self.instances = {}
        self._instances_version = 0
        self.instance_summaries = {}
        # BUG_0567 A: refresh_session_endpoint_snapshot resolves each live root's log
        # path from the logger registry, so the double must expose a real dict here.
        self.instance_loggers = {}
        # [BUG_0467] The real AgentPool always carries these (pool/core.py:274);
        # load_session_from_log now discards the loaded root from terminated_instances
        # under _pool_lock, so this double must expose both to stay pool-faithful.
        self.terminated_instances = set()
        self._pool_lock = threading.RLock()
        self._execution = SimpleNamespace(_state_lock=threading.RLock())
        # workspace_dir=None → the real _parse_json_input falls back to DEFAULT_WORKSPACE for any
        # relative path; our JSONL input is parsed line-by-line (Strategy 2) so no file I/O occurs.
        self._logger = SimpleNamespace(
            _lock=threading.RLock(),
            _loggers={},
            log_dir='.',
            workspace_dir=None,
        )
        if api_router is not None:
            self.api_router = api_router

    # Minimal stand-ins for the helpers load_session_from_log calls (real ones live on other mixins).
    def _dismiss_all_instances(self, exclude=None):
        # No-op in the double: we start with an empty pool, so there is nothing to dismiss.
        return 0

    def _resolve_instance_name(self, name):
        # Minimal stand-in for the real name resolver (strips/normalises; here: identity).
        return str(name).strip() if name else 'RecoveredSession'


def _make_pool(router):
    """A pool double that exposes api_router so release_slot_permit can recover it end-to-end."""
    return _PoolDouble(api_router=router)


def _attach_permit(holder, router, name):
    """Give a holder a live slot permit + state lock so release_slot_permit can capture/release it."""
    pool = router.scheduler._get_or_create_pool(SHARED_BASE, 0)
    rel = router.scheduler.acquire(SHARED_BASE, 0, instance_name=name, agent_class='orchestrator')
    holder._slot_release = rel
    holder._slot_key = pool.key if pool is not None else None


def _sample_log(instance_name):
    """A minimal valid JSONL session log: one system + one user message (→ non-empty working set)."""
    lines = [
        json.dumps({'role': 'system', 'content': 'You are a test orchestrator.'}),
        json.dumps({'role': 'user', 'content': 'Do the thing.',
                    'metadata': {'instance_name': instance_name, 'agent_class': 'Orchestrator'}}),
    ]
    return '\n'.join(lines)


class TestSessionRestorePoolRef:

    def test_load_session_from_log_sets_pool_ref(self, router):
        """T1.5 Change 1 (PRIMARY): a session-restored instance must carry ``_pool_ref``.

        Pre-fix, load_session_from_log installs the fresh AgentInstance without setting _pool_ref →
        it stays None → release_slot_permit cannot recover the router → the _last_released_endpoint
        write and committed/held cleanup are silently skipped (the incident). Post-fix, _pool_ref is
        set to the pool (the same `self` the method runs on), mirroring lifecycle.py:90.
        """
        pool = _make_pool(router)
        log_text = _sample_log('Maine')

        status = pool.load_session_from_log(
            log_text, target_instance='Maine', clear_sub_agents_before_load=False)

        assert not str(status).startswith('Error'), f"session load failed: {status}"
        # The restored instance was installed into the pool:
        inst = pool.instances.get('Maine')
        assert inst is not None, 'load_session_from_log did not install an instance named Maine'
        # THE FIX (Change 1): _pool_ref must be set so release_slot_permit can recover the router.
        assert inst._pool_ref is not None, \
            'T1.5: load_session_from_log did not set _pool_ref on the restored instance — ' \
            'release_slot_permit will silently skip the _last_released_endpoint write'
        # And it must point at THIS pool (the same object the method ran on):
        assert inst._pool_ref is pool, \
            'T1.5: restored instance _pool_ref does not point at the pool that installed it'
        # ...and that pool exposes the router under test (what _get_router_from_holder reads).
        assert getattr(inst._pool_ref, 'api_router', None) is router, \
            'T1.5: restored instance _pool_ref.api_router is not the expected router'


class TestSessionRestoreReleaseLastReleasedEndpoint:

    def test_session_restored_release_no_recovery_warning(self, router, caplog):
        """T1.5: releasing a session-restored holder emits the marker DEBUG and ZERO recovery WARNINGs.

        The incident's signature was a double "router recovery failed on release" WARNING per release
        (slot_queue.py). Post-fix, a session-restored holder carries _pool_ref, so router recovery
        succeeds and the release writes exactly one ``[SLOT] {name}: last_released_endpoint → {id}``
        DEBUG with NO "router recovery failed" WARNING.
        """
        import logging

        _add_endpoint(router, 'a', SHARED_BASE, model=A_MODEL, concurrency_limit=0)
        _add_endpoint(router, 'b', SHARED_BASE, model=B_MODEL, concurrency_limit=0)
        A_ID = router._endpoint_id_for_key(normalize_api_base(SHARED_BASE), A_MODEL)
        B_ID = router._endpoint_id_for_key(normalize_api_base(SHARED_BASE), B_MODEL)

        # Stale-A global marker (the incident's precondition).
        with router._lock:
            router._last_released_endpoint = A_ID

        pool = _make_pool(router)
        status = pool.load_session_from_log(_sample_log('Maine'),
                                            target_instance='Maine',
                                            clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"
        holder = pool.instances.get('Maine')
        assert getattr(holder._pool_ref, 'api_router', None) is router
        _attach_permit(holder, router, 'Maine')

        # Maine committed B (the endpoint it ran on).
        with router._lock:
            router._instance_committed_endpoint['Maine'] = \
                (normalize_api_base(SHARED_BASE), B_MODEL)

        # Target the ACTUAL live emitter (the shared log.logger object), not an ancestor
        # name. init_logging() may have left it (or a per-instance child) at an explicit
        # INFO level, which filters the marker DEBUG before it reaches caplog; setting the
        # root level alone is not enough when the emitting logger carries its own level.
        from agent_cascade.log import logger as app_logger
        with caplog.at_level(logging.DEBUG, logger=app_logger.name):
            ok = release_slot_permit(holder, 'Maine', action='drop-exit')
        assert ok is True, 'release_slot_permit should have captured and released a live permit'

        # THE marker must be refreshed to Maine's endpoint (B), not stay stale (A).
        assert router._last_released_endpoint == B_ID, \
            f"T1.5: session-restored release did not refresh _last_released_endpoint — " \
            f"expected B id {B_ID}, got {router._last_released_endpoint!r} (stale A = {A_ID})"

        # Exactly ONE marker-write DEBUG line for Maine, and ZERO "router recovery failed" WARNINGs.
        marker_writes = [r for r in caplog.records
                         if 'Maine' in r.getMessage()
                         and 'last_released_endpoint →' in r.getMessage()]
        assert len(marker_writes) == 1, \
            f"T1.5: expected exactly one last_released_endpoint DEBUG for Maine, " \
            f"got {len(marker_writes)}: {[r.getMessage() for r in marker_writes]}"

        recovery_warnings = [r for r in caplog.records
                             if r.levelno == logging.WARNING
                             and 'router recovery failed' in r.getMessage()]
        assert not recovery_warnings, \
            f"T1.5: session-restored release still logged a router-recovery WARNING " \
            f"(the incident's signature): {[r.getMessage() for r in recovery_warnings]}"

# ── BUG_0455: enforcement plane — load swaps the live global OM (Phase 2 + 4a) ──

def _log_with_folders(instance_name, folders_ro, folders_rw):
    """JSONL whose line-1 metadata dict carries work-folder keys (what Phase 1 persists),
    plus system + user messages so the working set is non-empty."""
    lines = [
        json.dumps({'metadata': {'instance_name': instance_name, 'agent_class': 'Orchestrator',
                                 'extra_work_folders_ro': folders_ro,
                                 'extra_work_folders_rw': folders_rw}}),
        json.dumps({'role': 'system', 'content': 'You are a test orchestrator.'}),
        json.dumps({'role': 'user', 'content': 'Do the thing.'}),
    ]
    return '\n'.join(lines)


class TestWorkFoldersRestoreOnLoad:
    """A restored session must grant (and show) the folders IT was saved with, not whatever
    the single global operation_manager currently holds."""

    def test_load_swaps_global_om_to_saved_folders(self, router, tmp_path):
        from agent_cascade.operation_manager import OperationManager
        om = OperationManager(base_dir=str(tmp_path / 'workspace'))  # agent_pool=None → no notify
        pool = _make_pool(router)
        pool.operation_manager = om

        # Start with a divergent global folder set.
        x = tmp_path / 'x'; x.mkdir()
        om.set_extra_work_folders([str(x)], [str(x)])

        a = tmp_path / 'a'; a.mkdir()
        b = tmp_path / 'b'; b.mkdir()
        c = tmp_path / 'c'; c.mkdir()
        status = pool.load_session_from_log(
            _log_with_folders('Maine', [str(a)], [str(b), str(c)]),
            target_instance='Maine', clear_sub_agents_before_load=False)

        assert not str(status).startswith('Error'), f"session load failed: {status}"

        # Phase 4a: enforcement plane now grants the SAVED folders, not the divergent [x].
        assert {Path(p).resolve() for p in om.extra_work_folders_ro} == {a.resolve()}
        assert {Path(p).resolve() for p in om.extra_work_folders_rw} == {b.resolve(), c.resolve()}

        # Phase 2: the raw saved set is stashed on the instance (display, Phase 3).
        inst = pool.instances['Maine']
        assert inst._saved_work_folders == {'ro': [str(a)], 'rw': [str(b), str(c)]}

    def test_load_without_folders_is_a_no_op(self, router, tmp_path):
        from agent_cascade.operation_manager import OperationManager
        om = OperationManager(base_dir=str(tmp_path / 'workspace'))
        pool = _make_pool(router)
        pool.operation_manager = om

        keep = tmp_path / 'keep'; keep.mkdir()
        om.set_extra_work_folders([str(keep)], [str(keep)])

        # _sample_log has no folder keys (an old session) → strict no-op.
        status = pool.load_session_from_log(
            _sample_log('Maine'), target_instance='Maine', clear_sub_agents_before_load=False)

        assert not str(status).startswith('Error'), f"session load failed: {status}"
        assert {Path(p).resolve() for p in om.extra_work_folders_rw} == {keep.resolve()}
        assert pool.instances['Maine']._saved_work_folders is None


def _log_with_priorities(instance_name, snapshot, agent_class='coder'):
    """JSONL whose line 1 is a metadata wrapper carrying an agent_priorities_snapshot.

    Mirrors what ``AgentInstanceLogger`` writes at save time (BUG_0456 Phase 1): the first
    line is a ``{'metadata': {...}}`` wrapper that ``_parse_json_input`` (Strategy 2) merges
    into the returned metadata dict; the following lines are the conversation. The user line
    carries NO top-level ``metadata`` key so it stays a message (see ``_parse_json_line``).
    """
    lines = [
        json.dumps({'metadata': {'agent_class': agent_class,
                                 'agent_priorities_snapshot': snapshot}}),
        json.dumps({'role': 'system', 'content': 'You are a test coder.'}),
        json.dumps({'role': 'user', 'content': 'Fix the bug.'}),
    ]
    return '\n'.join(lines)


def _spy_set_agent_priorities(router):
    """Wrap ``router.set_agent_priorities`` to record ``(agent_type, [ids])`` calls.

    The Phase-3a restore is a CONTENT no-op by design — it re-applies the already-current
    list under the opt-in gate — so asserting the final global value can NEVER distinguish
    "restore ran" from "restore skipped" (deleting the restore block leaves value-only tests
    green). Recording the set_agent_priorities ARGUMENTS is the only falsifiable check on that
    branch. Install AFTER test setup so the spy captures only load-time calls. ``APIRouter`` is
    not slotted, so the instance-attribute override shadows the bound method; the original is
    still invoked, so behavior (validation / cursor reset / _save) is preserved.
    """
    calls = []
    orig = router.set_agent_priorities

    def _spy(agent_type, endpoint_ids):
        calls.append((agent_type, list(endpoint_ids)))
        return orig(agent_type, endpoint_ids)

    router.set_agent_priorities = _spy
    return calls


class TestEndpointPrioritiesRestore:
    """BUG_0456: per-agent-class endpoint fallback lists round-trip through save/load.

    Uses the real ``load_session_from_log`` + a real (isolated) router, mirroring the work-
    folder tests above. Endpoints added via ``_add_endpoint`` get deterministic ids (``ep_<name>``).
    Because the opt-in gate makes a same-config restore a content no-op, the load-bearing
    assertions spy on ``set_agent_priorities`` (see ``_spy_set_agent_priorities``).
    """

    def test_round_trip_restores_snapshot(self, router):
        """Save {'coder':[e1,e2]} → load → restore branch fires with the saved list.

        The spy is the falsifiable assertion: with the Phase-3a block removed, set_agent_priorities
        is never called during load and this fails. The final global value is also checked (belt).
        """
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5101/v1')
        e2 = _add_endpoint(router, 'e2', 'http://127.0.0.1:5102/v1')
        router.set_agent_priorities('coder', [e1, e2])  # config active "when saved"
        snap = {'coder': [e1, e2]}
        calls = _spy_set_agent_priorities(router)  # install AFTER setup

        pool = _make_pool(router)
        status = pool.load_session_from_log(
            _log_with_priorities('Maine', snap),
            target_instance='Maine', clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"

        inst = pool.instances.get('Maine')
        assert inst is not None
        assert inst._saved_agent_priorities == snap          # Phase 2: raw snapshot stashed
        assert ('coder', [e1, e2]) in calls                  # Phase 3: restore branch actually ran
        assert router.get_agent_priorities('coder') == [e1, e2]  # global resolves to saved list

    def test_trims_dead_endpoint_on_restore(self, router):
        """Save [e1,e2,e3], delete e2, load → the restore is fed the TRIMMED [e1,e3], never the raw save.

        Endpoint ids are uuid4, so a removed endpoint's id is dead and must be trimmed. After
        ``remove_endpoint`` the live global is already [e1,e3] (remove_endpoint auto-prunes it,
        router.py:470-474) — so the final GLOBAL value [e1,e3] does NOT by itself prove our trim
        ran. The falsifiable assertion is on the spy argument: the trimmed [e1,e3] was passed, and
        the raw (untrimmed) [e1,e2,e3] was NEVER passed. A naive raw pass-through, or a broken
        trim (which would make trimmed != current and skip the call), both fail this.
        """
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5111/v1')
        e2 = _add_endpoint(router, 'e2', 'http://127.0.0.1:5112/v1')
        e3 = _add_endpoint(router, 'e3', 'http://127.0.0.1:5113/v1')
        router.set_agent_priorities('coder', [e1, e2, e3])
        snap = {'coder': [e1, e2, e3]}  # captured while all three existed
        router.remove_endpoint(e2)       # e2 dead; live global auto-pruned to [e1, e3]
        calls = _spy_set_agent_priorities(router)  # install AFTER the removal

        pool = _make_pool(router)
        status = pool.load_session_from_log(
            _log_with_priorities('Maine', snap),
            target_instance='Maine', clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"

        assert ('coder', [e1, e3]) in calls                  # trim ran: trimmed list passed
        assert ('coder', [e1, e2, e3]) not in calls          # raw (untrimmed) save never passed
        assert router.get_agent_priorities('coder') == [e1, e3]  # dead id absent
        assert pool.instances['Maine']._saved_agent_priorities == snap  # Phase 2 stash is the raw save

    def test_skips_restore_when_user_changed_config(self, router):
        """Save [e1], change global to [e1,e4], load → no restore call for this class.

        Opt-in rule: trimmed [e1] != current [e1,e4] → prefer the (newer) current config. The
        spy shows no 'coder' restore call (an always-restore bug would call it and fail this),
        while the Phase-2 stash is still set.
        """
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5121/v1')
        e4 = _add_endpoint(router, 'e4', 'http://127.0.0.1:5124/v1')
        snap = {'coder': [e1]}  # saved when coder had only e1
        router.set_agent_priorities('coder', [e1, e4])  # user changed config after save
        calls = _spy_set_agent_priorities(router)  # install AFTER setup

        pool = _make_pool(router)
        status = pool.load_session_from_log(
            _log_with_priorities('Maine', snap),
            target_instance='Maine', clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"

        assert all(at != 'coder' for at, _ in calls)         # opt-in skipped this class
        assert router.get_agent_priorities('coder') == [e1, e4]  # current preserved (no clobber)
        assert pool.instances['Maine']._saved_agent_priorities == snap  # Phase 2 stash still set

    def test_snapshot_absent_is_a_no_op(self, router):
        """Old session with no snapshot key → no restore call, global unchanged, stash None."""
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5131/v1')
        router.set_agent_priorities('coder', [e1])
        calls = _spy_set_agent_priorities(router)  # install AFTER setup

        pool = _make_pool(router)
        # _sample_log carries no agent_priorities_snapshot key (a legacy log).
        status = pool.load_session_from_log(
            _sample_log('Maine'), target_instance='Maine', clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"

        assert all(at != 'coder' for at, _ in calls)         # strict no-op
        assert router.get_agent_priorities('coder') == [e1]  # unchanged
        assert pool.instances['Maine']._saved_agent_priorities is None  # legacy log → no stash


# ── BUG_0567 Part A helpers ──────────────────────────────────────────────────


def _write_manifest(sessions_dir, session_id, *, active_log_path, snapshot=None,
                    agent_class='orchestrator', parent_instance='', last_update=''):
    """Write a ROOT (or subagent, if parent_instance set) manifest via the real writer.

    active_log_path must reference the log filename so resolve_session_file can find the
    manifest from that log (its own dir / 'sessions')."""
    sessions_dir.mkdir(parents=True, exist_ok=True)
    sf = SessionFile(
        session_id=session_id,
        agent_class=agent_class,
        instance_name=session_id,
        active_log_path=str(active_log_path),
        parent_instance=parent_instance,
        last_update=last_update,
        agent_priorities_snapshot=dict(snapshot) if snapshot else {},
    )
    return write_session_file(sf, sessions_dir)


def _root_instance(name, parent=None):
    """Minimal live-instance double: refresh only reads parent_instance off it."""
    return SimpleNamespace(instance_name=name, parent_instance=parent)


def _logger(path):
    """Minimal logger double: refresh resolves log paths only via .log_path."""
    return SimpleNamespace(log_path=str(path))


class TestEndpointSnapshotManifest:
    """BUG_0567 Part A: the session-file manifest is the authoritative source of truth for
    the per-class endpoint fallback map, and a reassignment refreshes every LIVE root's
    manifest. Drives the real pool helper (router._save() early-returns under pytest, so the
    manifest side effect is proven through refresh_session_endpoint_snapshot + load, never _save)."""

    def test_manifest_wins_over_line1_metadata(self, router, tmp_path):
        """A.1: when a manifest carries the snapshot it beats line-1 metadata. Fails pre-fix
        (restore reads line-1 {coder:[e1]}); passes post-fix ({coder:[e2]} from manifest)."""
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5161/v1')
        e2 = _add_endpoint(router, 'e2', 'http://127.0.0.1:5162/v1')
        log_path = tmp_path / 'Maine.jsonl'
        log_path.write_text(_log_with_priorities('Maine', {'coder': [e1]}), encoding='utf-8')
        _write_manifest(tmp_path / 'sessions', 'Maine',
                        active_log_path=log_path, snapshot={'coder': [e2]})

        pool = _make_pool(router)
        status = pool.load_session_from_log(str(log_path), target_instance='Maine',
                                            clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), status
        inst = pool.instances.get('Maine')
        assert inst is not None, 'load did not install the instance'
        assert inst._saved_agent_priorities == {'coder': [e2]}, \
            'manifest must win over line-1 metadata for the endpoint snapshot'

    def test_reassign_refreshes_live_root_manifest(self, router, tmp_path):
        """A.2/A.3: a reassignment (here driven via the pool helper, which is exactly what
        the 4 handlers call) writes the live router map into the live root manifest."""
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5171/v1')
        e2 = _add_endpoint(router, 'e2', 'http://127.0.0.1:5172/v1')
        router.set_agent_priorities('coder', [e1])
        log_path = tmp_path / 'Maine.jsonl'
        pool = _make_pool(router)
        pool.instances['Maine'] = _root_instance('Maine')
        pool.instance_loggers['Maine'] = _logger(log_path)
        manifest = _write_manifest(tmp_path / 'sessions', 'Maine',
                                   active_log_path=log_path, snapshot={'coder': []})

        assert pool.refresh_session_endpoint_snapshot() == 1
        # router.agent_priorities stores the canonical capitalized class key — the manifest
        # mirror must carry exactly that (same source as the line-1 logger mirror).
        assert load_session_file(manifest).agent_priorities_snapshot == {'Coder': [e1]}

        router.set_agent_priorities('coder', [e1, e2])   # reassign again
        assert pool.refresh_session_endpoint_snapshot() == 1
        assert load_session_file(manifest).agent_priorities_snapshot == {'Coder': [e1, e2]}

    def test_refresh_skips_parked_and_subagent(self, router, tmp_path):
        """A.2: only LIVE roots refresh. A parked root (absent from pool.instances after park)
        keeps its saved config, and a live SUBAGENT manifest is never overwritten."""
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5181/v1')
        e2 = _add_endpoint(router, 'e2', 'http://127.0.0.1:5182/v1')
        router.set_agent_priorities('coder', [e2])
        pool = _make_pool(router)
        root_log = tmp_path / 'live_root.jsonl'
        sub_log = tmp_path / 'live_sub.jsonl'
        parked_log = tmp_path / 'parked_root.jsonl'
        pool.instances['live_root'] = _root_instance('live_root')                       # live → refresh
        pool.instances['live_sub'] = _root_instance('live_sub', parent='live_root')      # subagent → skip
        pool.instance_loggers.update({
            'live_root': _logger(root_log), 'live_sub': _logger(sub_log),
            'parked_root': _logger(parked_log),
        })
        root_m = _write_manifest(tmp_path / 'sessions', 'live_root', active_log_path=root_log)
        sub_m = _write_manifest(tmp_path / 'sessions', 'live_sub', active_log_path=sub_log,
                                parent_instance='live_root')
        parked_m = _write_manifest(tmp_path / 'sessions', 'parked_root', active_log_path=parked_log,
                                   snapshot={'coder': [e1]})
        # non-vacuity: the parked manifest genuinely starts with its own saved config.
        assert load_session_file(parked_m).agent_priorities_snapshot == {'coder': [e1]}

        assert pool.refresh_session_endpoint_snapshot() == 1   # only the live root
        assert load_session_file(root_m).agent_priorities_snapshot == {'Coder': [e2]}
        assert load_session_file(sub_m).agent_priorities_snapshot == {}, 'subagent must stay untouched'
        assert load_session_file(parked_m).agent_priorities_snapshot == {'coder': [e1]}, \
            'a parked (absent) root must keep the config it saved'

    def test_refresh_writer_failure_is_best_effort(self, router, tmp_path, monkeypatch):
        """A.2: a manifest write failure must never propagate into the handler — the refresh
        swallows it; router state stays correct."""
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5191/v1')
        router.set_agent_priorities('coder', [e1])
        log_path = tmp_path / 'Maine.jsonl'
        pool = _make_pool(router)
        pool.instances['Maine'] = _root_instance('Maine')
        pool.instance_loggers['Maine'] = _logger(log_path)
        _write_manifest(tmp_path / 'sessions', 'Maine', active_log_path=log_path)

        import agent_cascade.session_file as sf_mod
        monkeypatch.setattr(sf_mod, 'write_session_file',
                            lambda *a, **k: (_ for _ in ()).throw(OSError('disk on fire')))
        count = pool.refresh_session_endpoint_snapshot()   # must NOT raise
        assert count == 0, 'a failed write must not count toward the refresh'
        assert router.get_agent_priorities('coder') == [e1]  # router state intact

    def test_restore_does_not_self_trigger_manifest_write(self, router):
        """A.4: the restore-time set_agent_priorities calls run with the endpoint-snapshot
        refresh MUTED, so a restore never writes a manifest into the file being hydrated.
        Pre-fix there is no mute counter, so the spy records 0 → RED."""
        e1 = _add_endpoint(router, 'e1', 'http://127.0.0.1:5199/v1')
        router.set_agent_priorities('coder', [e1])
        snap = {'coder': [e1]}   # trimmed == current → the restore branch runs set_agent_priorities
        pool = _make_pool(router)
        observed = []
        orig = router.set_agent_priorities

        def _spy(agent_type, endpoint_ids):
            observed.append(getattr(pool, '_endpoint_snapshot_muted', 0))
            return orig(agent_type, endpoint_ids)

        router.set_agent_priorities = _spy   # install AFTER setup
        status = pool.load_session_from_log(
            _log_with_priorities('Maine', snap), target_instance='Maine',
            clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), status
        assert observed, 'restore branch did not run set_agent_priorities (test proves nothing)'
        assert any(m >= 1 for m in observed), \
            'set_agent_priorities during restore must run while refresh is muted'
        assert getattr(pool, '_endpoint_snapshot_muted', 0) == 0, \
            'mute depth must be fully unwound after load'
        # Belt: while muted, the refresh itself is a strict no-op.
        pool._endpoint_snapshot_muted = 1
        assert pool.refresh_session_endpoint_snapshot() == 0
        pool._endpoint_snapshot_muted = 0
