"""BUG_0473 P5: retention reaper is session-aware (never ages a live active log).

The destructive retention sweeps in ``agent_cascade.utils.log_retention``
(``_sweep_root`` = Z1 gzip/delete, ``_collect_root_candidates_7z`` = Z2 7z-pack) must SKIP
any ``*.jsonl`` a live session manifest still points at as its ``active_log_path`` — even if the
log is old — while still packing a sealed chapter and honouring the ``min_keep`` floor.

Since BUG_0476 the reaper is manifest-only: the single ``resolve_session_file`` reference check
protects the active log; any other old top-level ``*.jsonl`` (not any manifest's active log) is
still packed. Since BUG_0529 the sweep is top-level-only — ``spine/`` subdirs are no longer
scanned, so only top-level files are candidates.

Everything runs under ``tmp_path`` with backdated mtimes; the background schedulers are never
started and no real archive is written outside the temp root.
"""

import os
import time
from pathlib import Path

import py7zr
import pytest

from agent_cascade import settings
from agent_cascade.session_file import (
    SessionFile,
    session_files_dir_for_log_dir,
    write_session_file,
)
from agent_cascade.utils import log_retention

_DAY = 24 * 60 * 60
PAYLOAD = b'{"hello": "world"}\n'


@pytest.fixture
def _feature_enabled(monkeypatch):
    """Force LOGS_ARCHIVE_7Z on so the 7z sweep tests exercise the real packing path.

    Not autouse: applied only to the tests that call ``archive_old_logs_7z`` (via ``usefixtures``
    / class ``pytestmark``); the gzip-only tests run on the module default.
    """
    monkeypatch.setattr(settings, 'LOGS_ARCHIVE_7Z', True)


def _write_log(path: Path, age_days: float) -> Path:
    """Write a small ``.jsonl`` file and backdate its mtime to ``age_days`` ago."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PAYLOAD)
    old = time.time() - age_days * _DAY
    os.utime(path, (old, old))
    return path


def _reference_manifest(log_dir: Path, *, session_id: str, active_log: Path) -> Path:
    """Write ``sessions/<session_id>.session.json`` whose ``active_log_path`` names ``active_log``.

    This is the manifest that makes ``active_log`` "live" for the resolver — the exact reference
    the reaper must respect. ``session_id`` == the active log's stem hits the resolver's fast path.
    """
    sf = SessionFile(
        session_id=session_id,
        agent_class='orchestrator',
        instance_name='Maine',
        active_log_path=str(active_log),
    )
    return write_session_file(sf, session_files_dir_for_log_dir(log_dir))


def _raw_manifest(log_dir: Path, session_id: str, content: bytes) -> Path:
    """Write raw ``content`` as ``sessions/<session_id>.session.json`` (no JSON validation).

    Used to plant a corrupt/truncated manifest at the exact path the resolver would load, to prove
    a present-but-unreadable reference still protects the active log.
    """
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f'{session_id}.session.json'
    path.write_bytes(content)
    return path


def _names(archive: Path) -> list[str]:
    """Sorted arcnames currently in ``archive`` (read-only)."""
    with py7zr.SevenZipFile(str(archive), 'r') as zf:
        return sorted(zf.getnames())


# ── Load-bearing invariant: a live session's active log is NEVER aged while referenced ──────

class TestActiveLogIsProtected:
    """Z1 (gzip) and Z2 (7z) both skip a manifest-referenced active log, even when old."""

    def test_gzip_path_does_not_archive_referenced_active_log(self, tmp_path):
        """An old active log referenced by a manifest survives the gzip sweep untouched."""
        root = tmp_path
        active = _write_log(root / 'active.jsonl', age_days=40)        # OLD but referenced
        unreferenced = _write_log(root / 'old.jsonl', age_days=40)     # OLD, not referenced
        _reference_manifest(root, session_id='active', active_log=active)

        result = log_retention.archive_old_logs(
            retention_days=30, archive=True, log_dir=root)

        assert active.exists() and active.read_bytes() == PAYLOAD      # protected by reference
        assert not unreferenced.exists()                               # control: the old one aged
        gz = root / 'archive' / 'old.jsonl.gz'
        assert gz.exists()
        assert result['archived'] == 1
        assert result['errors'] == []

    @pytest.mark.usefixtures('_feature_enabled')
    def test_7z_path_does_not_pack_referenced_active_log(self, tmp_path):
        """An old active log referenced by a manifest is never packed by the 7z sweep."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        active = _write_log(root / 'active.jsonl', age_days=40)        # OLD but referenced
        _reference_manifest(root, session_id='active', active_log=active)

        result = log_retention.archive_old_logs_7z(
            retention_days=30, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 0
        assert active.exists() and active.read_bytes() == PAYLOAD      # protected by reference
        assert not archive.exists()                                    # nothing to pack → no archive
        assert result['errors'] == []

    @pytest.mark.usefixtures('_feature_enabled')
    def test_protection_is_by_reference_not_path(self, tmp_path):
        """No manifest → the same old file IS packed, proving the reference (not the stem)
        is what protects it (the resolver is consulted only when a manifest points at the log)."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        stale = _write_log(root / 'active.jsonl', age_days=40)
        # Same name as the protected test, but no manifest references it.
        assert not session_files_dir_for_log_dir(root).exists()

        result = log_retention.archive_old_logs_7z(
            retention_days=30, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 1
        assert not stale.exists()


# ── Unreferenced old top-level logs still get packed ──────────────────────────────────

class TestUnreferencedOldFilePacked:
    @pytest.mark.usefixtures('_feature_enabled')
    def test_unreferenced_old_top_level_is_packed_active_not(self, tmp_path):
        """An unreferenced old top-level log IS packed; the referenced active log is not.

        Confirms the session-aware decision after BUG_0529's top-level-only sweep: an old
        top-level ``*.jsonl`` named by no manifest is aged, while the manifest-referenced active
        log of the same age survives.
        """
        root = tmp_path
        archive = root / 'logs_archive.7z'
        active = _write_log(root / 'sid1.jsonl', age_days=40)          # referenced → protected
        extra = _write_log(root / 'c1.jsonl', age_days=40)             # unreferenced → packed
        _reference_manifest(root, session_id='sid1', active_log=active)

        result = log_retention.archive_old_logs_7z(
            retention_days=30, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 1                                   # only the unreferenced file
        assert not extra.exists()
        assert f'{root.name}/c1.jsonl' in _names(archive)
        assert active.exists() and active.read_bytes() == PAYLOAD      # active untouched


# ── min_keep floor still holds, independently of the reference guard ────────────────────

class TestMinKeepFloorHolds:
    @pytest.mark.usefixtures('_feature_enabled')
    def test_floor_and_reference_guard_are_independent(self, tmp_path):
        """An old referenced active log survives by the GUARD (not the floor), while the
        floor keeps exactly the ``min_keep`` newest of the remaining (unreferenced) candidates.

        The active log is the OLDEST file, so the floor would never keep it — if it survives, it
        survived because of the reference guard, proving the two mechanisms are independent and
        the floor still governs the non-referenced survivors.
        """
        root = tmp_path
        archive = root / 'logs_archive.7z'
        # Ages: active=50 (oldest, referenced) ; s3=10, s2=12, s1=14 (newest=10).
        active = _write_log(root / 'active.jsonl', age_days=50)
        s1 = _write_log(root / 's1.jsonl', age_days=14)
        s2 = _write_log(root / 's2.jsonl', age_days=12)
        s3 = _write_log(root / 's3.jsonl', age_days=10)
        _reference_manifest(root, session_id='active', active_log=active)

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=1, archive_path=archive, roots=[root])

        # active is skipped by the guard → not a candidate → can't consume a floor slot.
        # Remaining candidates newest-first: s3 (10d) kept by floor; s2, s1 packed.
        assert result['packed'] == 2
        assert result['skipped_min_keep'] == 1                         # floor kept exactly one (s3)
        assert active.exists()                                         # held by reference guard
        assert s3.exists()                                             # held by min_keep floor
        assert not s2.exists() and not s1.exists()                     # oldest two packed
        packed_basenames = {n.rsplit('/', 1)[-1] for n in _names(archive)}
        assert packed_basenames == {'s2.jsonl', 's1.jsonl'}


# ── Fault safety: a present-but-CORRUPT manifest still protects the active log ───────────

class TestCorruptManifestIsStillLive:
    """`resolve_session_file` swallows a corrupt manifest to ``None`` (it never raises), so a bare
    ``is not None`` check would treat an unreadable reference as "not live" and DELETE it. The guard
    disambiguates via on-disk existence of ``<stem>.session.json``: present-but-unreadable ⇒ live.
    """

    # A truncated/garbage manifest whose prefix WOULD have named active.jsonl. JSON-parsing fails,
    # so load_session_file -> None, but the FILE exists at the fast-path path, marking the log live.
    _CORRUPT = b'{"active_log_path": "'  # truncated before the value/closing brace

    @pytest.mark.usefixtures('_feature_enabled')
    def test_corrupt_manifest_does_not_pack_active_log(self, tmp_path):
        """An old active log with a corrupt `<stem>.session.json` is never packed."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        active = _write_log(root / 'active.jsonl', age_days=40)        # OLD but referenced (corrupt)
        _raw_manifest(root, 'active', self._CORRUPT)
        # Sanity: the resolver itself reports no manifest (it swallowed the fault to None).
        from agent_cascade.session_file import resolve_session_file
        assert resolve_session_file(active) is None

        result = log_retention.archive_old_logs_7z(
            retention_days=30, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 0
        assert active.exists() and active.read_bytes() == PAYLOAD      # protected despite corrupt ref
        assert not archive.exists()                                    # nothing packed → no archive
        assert result['errors'] == []

    def test_corrupt_manifest_does_not_archive_active_log(self, tmp_path):
        """gzip(Z1) path → the corrupt-referenced active log survives; an unreferenced old log ages."""
        root = tmp_path
        active = _write_log(root / 'active.jsonl', age_days=40)        # corrupt-referenced → live
        unreferenced = _write_log(root / 'old.jsonl', age_days=40)     # not referenced → ages
        _raw_manifest(root, 'active', self._CORRUPT)

        result = log_retention.archive_old_logs(
            retention_days=30, archive=True, log_dir=root)

        assert active.exists() and active.read_bytes() == PAYLOAD      # not gzipped
        assert not unreferenced.exists()                               # control: aged
        assert (root / 'archive' / 'old.jsonl.gz').exists()
        assert result['archived'] == 1


# ── Reference-predicate isolation: exactly the referenced log is protected ──────────────

class TestReferencePredicateIsolation:
    """Prove the guard keys on the REFERENCE, not on the filename, directory, or "a sessions dir
    exists". A co-located unrelated file under a populated ``sessions/`` must still age.
    """

    @pytest.mark.usefixtures('_feature_enabled')
    def test_one_log_named_by_two_manifests_is_protected(self, tmp_path):
        """A single old log referenced as active_log_path by TWO manifests is protected;
        an unreferenced co-located old log is still packed (the reference, not the stem, protects)."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        shared = _write_log(root / 'shared.jsonl', age_days=40)        # named by BOTH manifests
        orphan = _write_log(root / 'orphan.jsonl', age_days=40)        # referenced by neither
        # Neither manifest is named <shared stem>; the resolver reaches the log only via
        # active_log_path scanning, proving it is the reference (not the stem) that protects.
        _reference_manifest(root, session_id='sidA', active_log=shared)
        _reference_manifest(root, session_id='sidB', active_log=shared)

        result = log_retention.archive_old_logs_7z(
            retention_days=30, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 1                                   # only the orphan packed
        assert shared.exists() and shared.read_bytes() == PAYLOAD      # double-referenced → live
        assert not orphan.exists()

    @pytest.mark.usefixtures('_feature_enabled')
    def test_manifest_naming_a_missing_log_does_not_protect_others(self, tmp_path):
        """A valid manifest whose active log is MISSING must not blanket-protect any co-located
        file; an unrelated old log with no manifest naming it is still packed."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        # X.session.json names X.jsonl, which does not exist on disk.
        _reference_manifest(root, session_id='xsid', active_log=root / 'missing.jsonl')
        assert not (root / 'missing.jsonl').exists()
        unrelated = _write_log(root / 'unrelated.jsonl', age_days=40)  # no manifest names it

        result = log_retention.archive_old_logs_7z(
            retention_days=30, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 1                                   # unrelated packed despite a populated sessions/
        assert not unrelated.exists()
