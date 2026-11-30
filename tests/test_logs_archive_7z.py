"""Scoped tests for the additive 7z log + L2-spine archive sweep
(``agent_cascade.utils.log_retention``).

Every test works on a throwaway temp directory (pytest ``tmp_path``) with backdated mtimes;
nothing touches the real logs/telemetry dirs, and no real archive is written outside the temp
root. ``py7zr`` is exercised for real when present (the "absent" case mocks the import), and
the startup thread is exercised with the sweep monkeypatched so it never reaches the workspace.
"""

import os
import sys
import threading
import time
from pathlib import Path

import py7zr
import pytest

from agent_cascade import settings
from agent_cascade.utils import log_retention
from agent_cascade.utils.log_retention import _7z_arcname

_DAY = 24 * 60 * 60
PAYLOAD = b'{"hello": "world"}\n'


@pytest.fixture(autouse=True)
def _feature_enabled(monkeypatch):
    """Force LOGS_ARCHIVE_7Z on for every test.

    ``archive_old_logs_7z`` reads this flag at call time; pinning it here keeps the suite
    hermetic to whatever the environment happens to set.
    """
    monkeypatch.setattr(settings, 'LOGS_ARCHIVE_7Z', True)


def _write_log(path: Path, age_days: float) -> Path:
    """Write a small .jsonl file and backdate its mtime to ``age_days`` ago."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PAYLOAD)
    old = time.time() - age_days * _DAY
    os.utime(path, (old, old))
    return path


def _names(archive: Path) -> list[str]:
    """Sorted arcnames currently in ``archive`` (read-only)."""
    with py7zr.SevenZipFile(str(archive), 'r') as zf:
        return sorted(zf.getnames())


class TestBasicSweep:
    """Only old, unlocked top-level + spine files are packed; fresh/locked are untouched."""

    def test_packs_only_old_unlocked(self, tmp_path):
        root = tmp_path
        archive = root / 'logs_archive.7z'
        old_top = _write_log(root / 'old_top.jsonl', age_days=10)
        old_spine = _write_log(root / 'spine' / 'old_spine.jsonl', age_days=10)
        fresh = _write_log(root / 'fresh.jsonl', age_days=0)
        locked = _write_log(root / 'locked.jsonl', age_days=10)
        (Path(str(locked) + '.lock')).write_bytes(b'12345')

        # min_keep=0 so the floor does not interfere with this age-cutoff test.
        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 2
        assert result['bytes_freed'] == 2 * len(PAYLOAD)
        assert result['errors'] == []
        assert result['skipped_min_keep'] == 0
        # Packed files removed from the live tree.
        assert not old_top.exists()
        assert not old_spine.exists()
        # Fresh and locked files survive untouched.
        assert fresh.exists() and fresh.read_bytes() == PAYLOAD
        assert locked.exists() and locked.read_bytes() == PAYLOAD
        # Both packed with their structure preserved (root name + relative path, forward slashes).
        rootname = root.name
        assert _names(archive) == sorted([
            f'{rootname}/old_top.jsonl',
            f'{rootname}/spine/old_spine.jsonl',
        ])

    def test_spine_file_included_and_non_spine_subdir_not(self, tmp_path):
        """Regression guard for the old top-level-only gap: spine/ is swept, other subdirs are not."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        spine = _write_log(root / 'inst1' / 'spine' / 'deep_spine.jsonl', age_days=10)
        other = _write_log(root / 'inst1' / 'debug' / 'not_archived.jsonl', age_days=10)

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 1  # exactly the spine file was packed
        assert result['errors'] == []
        assert not spine.exists()
        assert f'{root.name}/inst1/spine/deep_spine.jsonl' in _names(archive)
        assert other.exists()  # only top-level + spine patterns match, not debug/


class TestIdempotency:
    def test_second_run_packs_nothing(self, tmp_path):
        root = tmp_path
        archive = root / 'logs_archive.7z'
        _write_log(root / 'a.jsonl', age_days=30)
        _write_log(root / 'b.jsonl', age_days=30)

        first = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])
        names_after_first = _names(archive)
        assert first['packed'] == 2

        second = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])
        assert second['packed'] == 0
        assert second['bytes_freed'] == 0
        assert _names(archive) == names_after_first  # archive entry count stable

    def test_already_archived_arcname_not_repacked(self, tmp_path):
        """A stale file already present in the archive (by arcname) is skipped: no double-add, not removed."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        dup = _write_log(root / 'dup.jsonl', age_days=30)
        arc = _7z_arcname(dup, root)
        with py7zr.SevenZipFile(str(archive), 'a') as zf:
            zf.write(str(dup), arcname=arc)

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 0
        assert result['errors'] == []
        assert dup.exists()  # not newly added, so not removed
        assert _names(archive).count(arc) == 1  # exactly once — no duplicate entry


class TestAtomicity:
    def test_write_failure_keeps_existing_archive_intact(self, tmp_path, monkeypatch):
        root = tmp_path
        archive = root / 'logs_archive.7z'
        seed = root / 'seed.jsonl'
        seed.write_bytes(b'OLD\n')
        with py7zr.SevenZipFile(str(archive), 'a') as zf:
            zf.write(str(seed), arcname='seed.jsonl')
        seed.unlink()
        before = _names(archive)
        assert before == ['seed.jsonl']

        # A stale candidate that must NOT end up committed because the append write fails.
        cand = _write_log(root / 'cand.jsonl', age_days=30)

        def _boom(self, *args, **kwargs):
            raise OSError('simulated mid-write failure')
        monkeypatch.setattr(py7zr.SevenZipFile, 'write', _boom)

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 0
        assert result['bytes_freed'] == 0
        assert result['errors']  # the failure is reported, not swallowed silently
        # The pre-existing archive is unchanged and readable.
        assert _names(archive) == before
        # The candidate was not removed (nothing was committed).
        assert cand.exists()
        # No half-written temp left behind.
        assert list(root.glob('*.tmp*')) == []


class TestPy7zrAbsent:
    def test_sweep_is_inert_when_py7zr_missing(self, tmp_path, monkeypatch):
        """A missing py7zr import must degrade to a logged no-op with no exception."""
        root = tmp_path
        archive = root / 'logs_archive.7z'
        stale = _write_log(root / 'stale.jsonl', age_days=30)

        # sys.modules['py7zr'] = None makes `import py7zr` raise ImportError.
        monkeypatch.setitem(sys.modules, 'py7zr', None)

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=archive, roots=[root])

        assert result['packed'] == 0
        assert result['bytes_freed'] == 0
        assert stale.exists()  # source untouched
        assert not archive.exists()  # no archive was created
        assert any('py7zr' in e for e in result['errors'])  # warning path was taken


class TestMinKeepFloor:
    def test_floor_keeps_n_newest(self, tmp_path):
        root = tmp_path
        archive = root / 'logs_archive.7z'
        # Ages 10..14 days → distinct mtimes; ages 10 & 11 are the two newest.
        files = [_write_log(root / f'f{i}.jsonl', age_days=age)
                 for i, age in enumerate((10, 11, 12, 13, 14))]

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=2, archive_path=archive, roots=[root])

        assert result['packed'] == 3  # 5 candidates - 2 kept
        assert result['skipped_min_keep'] == 2
        remaining = {f for f in files if f.exists()}
        assert remaining == {files[0], files[1]}  # the two newest survive
        packed_basenames = {n.rsplit('/', 1)[-1] for n in _names(archive)}
        assert packed_basenames == {'f2.jsonl', 'f3.jsonl', 'f4.jsonl'}  # oldest three

    def test_floor_with_count_le_n_packs_nothing(self, tmp_path):
        root = tmp_path
        archive = root / 'logs_archive.7z'
        files = [_write_log(root / f'g{i}.jsonl', age_days=40) for i in range(3)]

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=5, archive_path=archive, roots=[root])

        assert result['packed'] == 0
        assert result['skipped_min_keep'] == 3
        assert all(f.exists() for f in files)  # whole root protected
        assert not archive.exists()


class TestDisabled:
    def test_feature_flag_off(self, tmp_path, monkeypatch):
        root = tmp_path
        stale = _write_log(root / 'stale.jsonl', age_days=40)
        monkeypatch.setattr(settings, 'LOGS_ARCHIVE_7Z', False)

        result = log_retention.archive_old_logs_7z(
            retention_days=7, min_keep=0, archive_path=root / 'logs_archive.7z', roots=[root])

        assert result['packed'] == 0
        assert stale.exists()

    def test_retention_days_zero_noop(self, tmp_path):
        root = tmp_path
        stale = _write_log(root / 'stale.jsonl', age_days=40)

        result = log_retention.archive_old_logs_7z(
            retention_days=0, min_keep=0, archive_path=root / 'logs_archive.7z', roots=[root])

        assert result['packed'] == 0
        assert stale.exists()


class TestStartupThread:
    def test_start_returns_daemon_thread_and_runs(self, monkeypatch):
        calls = []

        def _fake_sweep():
            calls.append(1)
            return {'packed': 0, 'bytes_freed': 0, 'errors': [], 'skipped_min_keep': 0}
        monkeypatch.setattr(log_retention, 'archive_old_logs_7z', _fake_sweep)

        thread = log_retention.start_logs_archive_7z_thread()
        assert isinstance(thread, threading.Thread)
        assert thread.daemon is True
        thread.join(timeout=5)
        assert not thread.is_alive()  # sweep ran and the thread finished (did not block)
        assert calls == [1]

    def test_start_swallows_sweep_exception(self, monkeypatch):
        calls = []

        def _boom():
            calls.append(1)
            raise RuntimeError('simulated sweep failure')
        monkeypatch.setattr(log_retention, 'archive_old_logs_7z', _boom)

        reached_hook = []
        original_hook = threading.excepthook
        threading.excepthook = lambda args: reached_hook.append(args.exc_type)
        try:
            thread = log_retention.start_logs_archive_7z_thread()
            thread.join(timeout=5)
        finally:
            threading.excepthook = original_hook

        assert calls == [1]
        assert not thread.is_alive()
        assert reached_hook == []  # exception was caught inside the worker, never reached the hook
