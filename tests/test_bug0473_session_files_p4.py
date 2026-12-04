"""BUG_0473 P4: FTS indexes session-pointered logs (flag-gated).

The FTS enumeration (``LogIndexer._index_logs`` → ``_enumerate_log_files``) is dual-read
behind ``SESSION_FILES_ENABLED`` (default OFF):

* **ON** — for each ``sessions/*.session.json`` it feeds ``active_log_path`` plus every
  ``chapter_log_paths`` entry into ``_index_one_log``. Chapters are enumerated *by the
  session file*, so a chapter in a subdir is indexed by construction and a packed-away
  chapter's rows are reaped by ``_prune_stale``.
* **OFF** — the legacy ``sorted(log_dir.glob('*.jsonl'))`` non-recursive scan, byte-for-byte
  unchanged: session files and chapter subdirs are invisible.

Everything runs under ``tmp_path``; ``self.log_dir`` stands in for the instance-scoped log dir
(``get_session_log_dir``) the indexer is constructed with, so the ``sessions/`` subdir hangs off
an already-resolved dir (instance isolation inherited — no ``make_instance_dir`` needed here).
"""

import json

from agent_cascade import settings
from agent_cascade.log_index import index_path_for, search_logs, update_index
from agent_cascade.session_file import (
    SessionFile,
    session_files_dir_for_log_dir,
    write_session_file,
)

METADATA = {'metadata': {'instance_name': 'Maine', 'agent_class': 'orchestrator'}}


def _entry(marker):
    """One message line whose content carries a unique single-token ``marker``."""
    return json.dumps({'role': 'user', 'content': f'discuss {marker} now',
                       'timestamp': '2026-01-01T00:00:00'})


def _log(log_dir, rel_path, marker):
    """Write a JSONL log at ``log_dir/rel_path`` (wrapper + one entry with ``marker``).

    ``rel_path`` may include a subdir so the file is out of reach of the top-level
    ``glob('*.jsonl')`` the OFF branch uses. Returns the absolute path.
    """
    path = log_dir / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join([json.dumps(METADATA), _entry(marker)]) + '\n',
                    encoding='utf-8')
    return path


def _session(log_dir, *, session_id, active, chapters=()):
    """Write ``sessions/<session_id>.session.json`` with the given log pointers."""
    sf = SessionFile(session_id=session_id, agent_class='orchestrator',
                     instance_name='Maine', active_log_path=active,
                     chapter_log_paths=list(chapters))
    return write_session_file(sf, session_files_dir_for_log_dir(log_dir))


def _markers_found(db, *markers):
    """Per-marker searchable flag, in argument order."""
    return {m: len(search_logs(db, m)) > 0 for m in markers}


def test_flag_on_indexes_active_and_two_chapters(tmp_path, monkeypatch):
    """ON → 1 active + 2 chapter logs: all three files' lines are indexed and searchable."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    active = _log(log_dir, 'sid1.jsonl', 'bravo')            # top-level, absolute pointer
    ch1 = _log(log_dir, 'sid1_ch1.jsonl', 'delta')           # top-level chapter
    ch2 = _log(log_dir, 'sid1_ch2.jsonl', 'foxtrot')         # top-level chapter
    _session(log_dir, session_id='sid1', active=str(active),
             chapters=[str(ch1), str(ch2)])

    counts = update_index(log_dir, sync=True)
    db = index_path_for(log_dir)
    assert counts['indexed'] == 3                             # one entry per file
    assert counts['errors'] == 0
    assert counts['log_files_total'] == 3
    found = _markers_found(db, 'bravo', 'delta', 'foxtrot')
    assert found == {'bravo': True, 'delta': True, 'foxtrot': True}


def test_flag_on_indexes_chapters_in_subdir(tmp_path, monkeypatch):
    """ON → a chapter in a subdir (relative pointer) is indexed, not missed.

    This is the guard whose non-vacuity is "reverting the session-pointer enumeration to
    the bare ``glob('*.jsonl')`` must make it fail": the legacy glob is non-recursive, so it
    never reaches ``chapters/``.
    """
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    active = _log(log_dir, 'sid1.jsonl', 'hotel')
    chapter = _log(log_dir, 'chapters/c1.jsonl', 'juliet')     # subdir, relative pointer
    _session(log_dir, session_id='sid1', active=str(active),
             chapters=['chapters/c1.jsonl'])

    update_index(log_dir, sync=True)
    found = _markers_found(index_path_for(log_dir), 'hotel', 'juliet')
    assert found == {'hotel': True, 'juliet': True}
    assert chapter.exists()


def test_flag_off_uses_legacy_glob_ignores_pointers_and_subdirs(tmp_path, monkeypatch):
    """OFF → the legacy ``glob('*.jsonl')`` is used unchanged: subdir chapters and session
    pointers are invisible (non-recursive scan reaches only top-level ``*.jsonl``)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', False)
    log_dir = tmp_path / 'logs'
    active = _log(log_dir, 'sid1.jsonl', 'hotel')
    _log(log_dir, 'chapters/c1.jsonl', 'juliet')              # subdir chapter (glob misses)
    _session(log_dir, session_id='sid1', active=str(active),
             chapters=['chapters/c1.jsonl'])

    counts = update_index(log_dir, sync=True)
    assert counts['log_files_total'] == 1                      # only the top-level *.jsonl
    found = _markers_found(index_path_for(log_dir), 'hotel', 'juliet')
    assert found == {'hotel': True, 'juliet': False}           # subdir chapter never indexed


def test_flag_on_prune_reaps_packed_away_chapter(tmp_path, monkeypatch):
    """ON → ``_prune_stale`` drops a chapter that has been 7z-packed away (file unlinked)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    active = _log(log_dir, 'sid1.jsonl', 'hotel')
    chapter = _log(log_dir, 'chapters/c1.jsonl', 'juliet')
    _session(log_dir, session_id='sid1', active=str(active),
             chapters=['chapters/c1.jsonl'])

    db = index_path_for(log_dir)
    update_index(log_dir, sync=True)
    assert _markers_found(db, 'hotel', 'juliet') == {'hotel': True, 'juliet': True}

    chapter.unlink()                                          # simulate packing it away
    counts = update_index(log_dir, sync=True, prune_dead_files=True)
    assert counts['pruned_log_files'] == 1                    # the vanished chapter reaped
    found = _markers_found(db, 'hotel', 'juliet')
    assert found == {'hotel': True, 'juliet': False}          # active untouched


def test_flag_on_no_manifests_falls_back_to_glob(tmp_path, monkeypatch):
    """ON but nothing minted yet → dual-read falls back to the legacy glob (no silent empty)."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    _log(log_dir, 'a.jsonl', 'mike')
    _log(log_dir, 'b.jsonl', 'november')

    counts = update_index(log_dir, sync=True)
    assert counts['log_files_total'] == 2
    assert _markers_found(index_path_for(log_dir), 'mike', 'november') == {
        'mike': True, 'november': True}


def test_flag_on_dedupes_duplicate_pointers(tmp_path, monkeypatch):
    """ON → one log referenced both as an ``active_log_path`` and a ``chapter_log_paths``
    entry (sid1), and again as ``active_log_path`` by a second manifest (sid2), is enumerated
    and indexed exactly ONCE — the normcase dedup collapses the three pointers to one file."""
    monkeypatch.setattr(settings, 'SESSION_FILES_ENABLED', True)
    log_dir = tmp_path / 'logs'
    shared = _log(log_dir, 'shared.jsonl', 'shared')
    # sid1 lists shared as its active log AND as a chapter; sid2 also lists it as active.
    _session(log_dir, session_id='sid1', active=str(shared), chapters=[str(shared)])
    _session(log_dir, session_id='sid2', active=str(shared))

    counts = update_index(log_dir, sync=True)
    assert counts['log_files_total'] == 1                        # 3 refs → 1 deduped file
    assert counts['indexed'] == 1                                # one entry, indexed once
    assert _markers_found(index_path_for(log_dir), 'shared') == {'shared': True}
