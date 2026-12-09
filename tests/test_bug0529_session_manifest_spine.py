"""BUG_0529: chapter-aware session resolution after L2 compression rotation.

When the manifest's active_log_path points at a head that has since been rotated
away, the listing falls back to the most recent sealed chapter log in
chapter_log_paths so the session stays loadable.
"""
import json
from pathlib import Path

from agent_cascade import settings
from agent_cascade.api_server import (
    _resolve_active_log,
    _session_from_manifest,
)
from agent_cascade.session_file import SessionFile

SID = 'orchestrator_Maine_20261203_141000123456'
INSTANCE = 'Maine'
CLASS = 'orchestrator'


def _sf(*, active_log_path: str, chapter_log_paths: list = None):
    return SessionFile(
        session_id=SID, agent_class=CLASS, instance_name=INSTANCE,
        active_log_path=active_log_path,
        chapter_log_paths=chapter_log_paths or [],
    )


def _log_file(log_dir: Path, name: str, content: str = '{"metadata":{}}'):
    log_dir.mkdir(parents=True, exist_ok=True)
    p = log_dir / name
    p.write_text(content + '\n', encoding='utf-8')
    return p


# ── _resolve_active_log chapter fallback ───────────────────────────────────

def test_stale_pointer_with_chapter_log_returns_chapter(tmp_path):
    """Stale active_log_path + an existing chapter log -> the chapter file, not None."""
    log_dir = tmp_path / 'logs'
    stale = log_dir / f'{SID}.jsonl'
    chap = _log_file(log_dir, f'{SID}_ch1.jsonl')
    resolved = _resolve_active_log(
        _sf(active_log_path=str(stale), chapter_log_paths=[str(chap)]), log_dir)
    assert resolved == chap


def test_stale_pointer_without_chapter_returns_none(tmp_path):
    """Stale pointer and no chapter logs -> None (dead-session behavior kept)."""
    log_dir = tmp_path / 'logs'
    stale = log_dir / f'{SID}.jsonl'
    resolved = _resolve_active_log(
        _sf(active_log_path=str(stale), chapter_log_paths=[str(stale)]), log_dir)
    assert resolved is None


def test_most_recent_chapter_wins(tmp_path):
    """When multiple chapter logs exist, the last one in the list (most recent) wins."""
    log_dir = tmp_path / 'logs'
    stale = log_dir / f'{SID}.jsonl'
    chap1 = _log_file(log_dir, f'{SID}_ch1.jsonl')
    chap2 = _log_file(log_dir, f'{SID}_ch2.jsonl')
    resolved = _resolve_active_log(
        _sf(active_log_path=str(stale), chapter_log_paths=[str(chap1), str(chap2)]), log_dir)
    assert resolved == chap2


def test_valid_pointer_returns_the_file(tmp_path):
    """An existing active_log_path resolves to the file itself, chapter fallback unused."""
    log_dir = tmp_path / 'logs'
    active = _log_file(log_dir, f'{SID}.jsonl')
    chap = _log_file(log_dir, f'{SID}_ch1.jsonl')
    resolved = _resolve_active_log(
        _sf(active_log_path=str(active), chapter_log_paths=[str(chap)]), log_dir)
    assert resolved == active


# ── _session_from_manifest chapter sizing ──────────────────────────────────

def test_session_from_manifest_chapter_is_loadable(tmp_path):
    """A chapter-resolved session lists loadable=True, size/mtime from the chapter file."""
    log_dir = tmp_path / 'logs'
    sessions_dir = log_dir / 'sessions'
    sessions_dir.mkdir(parents=True)

    chap = _log_file(log_dir, f'{SID}_ch1.jsonl', content='{"metadata":{}}')
    sf = _sf(active_log_path=str(log_dir / f'{SID}.jsonl'),  # stale
             chapter_log_paths=[str(chap)])
    manifest_path = sessions_dir / f'{SID}.session.json'
    manifest_path.write_text(json.dumps(sf.to_dict()), encoding='utf-8')

    sess = _session_from_manifest(sf, log_dir, manifest_path)
    assert sess['loadable'] is True, f'chapter session must be loadable; got {sess}'
    assert sess['size'] == chap.stat().st_size
    assert sess['path'] == str(chap)
