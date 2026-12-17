"""BUG_0473 P4: FTS indexes session-pointered logs (manifest-only since BUG_0476).

The FTS enumeration (``LogIndexer._index_logs`` → ``_enumerate_log_files``) reads the session
manifests exclusively:

* for each ``sessions/*.session.json`` it feeds ``active_log_path`` plus every
  ``chapter_log_paths`` entry into ``_index_one_log``. Chapters are enumerated *by the
  session file*, so a chapter in a subdir is indexed by construction and a packed-away
  chapter's rows are reaped by ``_prune_stale``.

The legacy ``sorted(log_dir.glob('*.jsonl'))`` scan was removed in BUG_0476: a tree with no
manifests enumerates nothing (``[]``) — indexing it is a no-op, not an error.

Everything runs under ``tmp_path``; ``self.log_dir`` stands in for the instance-scoped log dir
(``get_session_log_dir``) the indexer is constructed with, so the ``sessions/`` subdir hangs off
an already-resolved dir (instance isolation inherited — no ``make_instance_dir`` needed here).
"""

import json

from agent_cascade.log_index import index_path_for, search_logs, update_index
from agent_cascade.log_index.indexer import LogIndexer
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

    ``rel_path`` may include a subdir so the file is out of reach of a top-level-only scan.
    Returns the absolute path.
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


def test_indexes_active_and_two_chapters(tmp_path):
    """1 active + 2 chapter logs: all three files' lines are indexed and searchable."""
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


def test_indexes_chapters_in_subdir(tmp_path):
    """A chapter in a subdir (relative pointer) is indexed, not missed.

    This is the guard whose non-vacuity is "reverting the session-pointer enumeration to
    the bare ``glob('*.jsonl')`` must make it fail": the legacy glob is non-recursive, so it
    never reaches ``chapters/``.
    """
    log_dir = tmp_path / 'logs'
    active = _log(log_dir, 'sid1.jsonl', 'hotel')
    chapter = _log(log_dir, 'chapters/c1.jsonl', 'juliet')     # subdir, relative pointer
    _session(log_dir, session_id='sid1', active=str(active),
             chapters=['chapters/c1.jsonl'])

    update_index(log_dir, sync=True)
    found = _markers_found(index_path_for(log_dir), 'hotel', 'juliet')
    assert found == {'hotel': True, 'juliet': True}
    assert chapter.exists()


def test_prune_reaps_packed_away_chapter(tmp_path):
    """``_prune_stale`` drops a chapter that has been 7z-packed away (file unlinked)."""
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


def test_no_manifests_enumerates_empty(tmp_path):
    """Only *.jsonl, no manifests → ``_enumerate_log_files`` returns [] (the glob fallback is gone).

    Companion to the p2 zero-manifest boot-scan guard: locks in the removed glob fallback —
    indexing a manifest-free tree is a no-op (BUG_0476, manifest-only).
    """
    log_dir = tmp_path / 'logs'
    _log(log_dir, 'a.jsonl', 'mike')
    _log(log_dir, 'b.jsonl', 'november')

    assert LogIndexer(log_dir)._enumerate_log_files() == []


def test_dedupes_duplicate_pointers(tmp_path):
    """One log referenced both as an ``active_log_path`` and a ``chapter_log_paths``
    entry (sid1), and again as ``active_log_path`` by a second manifest (sid2), is enumerated
    and indexed exactly ONCE — the normcase dedup collapses the three pointers to one file."""
    log_dir = tmp_path / 'logs'
    shared = _log(log_dir, 'shared.jsonl', 'shared')
    # sid1 lists shared as its active log AND as a chapter; sid2 also lists it as active.
    _session(log_dir, session_id='sid1', active=str(shared), chapters=[str(shared)])
    _session(log_dir, session_id='sid2', active=str(shared))

    counts = update_index(log_dir, sync=True)
    assert counts['log_files_total'] == 1                        # 3 refs → 1 deduped file
    assert counts['indexed'] == 1                                # one entry, indexed once
    assert _markers_found(index_path_for(log_dir), 'shared') == {'shared': True}


def test_manifest_pointer_cache_invalidates_on_rewrite(tmp_path):
    """Rewriting a manifest (same session id, same-size payload) is picked up.

    The manifest-pointer cache is keyed by stat identity, so the atomic rewrite
    changes inode/mtime and the newly referenced log is indexed next pass.
    """
    log_dir = tmp_path / 'logs'
    first = _log(log_dir, 'first.jsonl', 'alpha')
    second = _log(log_dir, 'second.jsonl', 'bravo')
    _session(log_dir, session_id='sid1', active=str(first))
    db = index_path_for(log_dir)
    update_index(log_dir, sync=True)
    assert _markers_found(db, 'alpha', 'bravo') == {'alpha': True, 'bravo': False}

    _session(log_dir, session_id='sid1', active=str(second))
    update_index(log_dir, sync=True)
    assert _markers_found(db, 'bravo') == {'bravo': True}


def test_prune_keeps_still_on_disk_file_after_manifest_removed(tmp_path):
    """The prune optimization only skips stats for files the pass saw; a log
    whose manifest disappeared but whose file still exists is still kept."""
    log_dir = tmp_path / 'logs'
    active = _log(log_dir, 'sid1.jsonl', 'hotel')
    manifest = _session(log_dir, session_id='sid1', active=str(active))
    db = index_path_for(log_dir)
    update_index(log_dir, sync=True)
    assert _markers_found(db, 'hotel') == {'hotel': True}

    manifest.unlink()
    counts = update_index(log_dir, sync=True, prune_dead_files=True)
    assert counts['pruned_log_files'] == 0
    assert _markers_found(db, 'hotel') == {'hotel': True}
