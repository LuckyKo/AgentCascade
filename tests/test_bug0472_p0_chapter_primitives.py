"""BUG_0472 P0: chapter-rotation FOUNDATION primitives (gate-protected, default OFF).

Covers the three additive primitives added behind ``settings.LOG_CHAPTERS_ENABLED``:

* ``is_sealed_chapter(path)`` — True iff line-1 metadata carries ``sealed: true``.
* ``AgentInstanceLogger.seal_current_as_chapter()`` — persists ``sealed: true`` to
  line-1 (full-file atomic rewrite), closes the handle, NO file move.
* ``AgentInstanceLogger.rotate_to_new_log()`` — atomic re-point to a fresh
  working-set log; the written lines must be byte-compatible with a normal log
  and the in-memory history reconciled so FINAL_SYNC does not re-log.

Plus the "no behavior change when off" proof: the flag defaults to False and
none of the primitives is wired into any existing code path.
"""

import copy
import json
import os

import pytest

from agent_cascade import settings
from agent_cascade.logger.agent_instance_logger import AgentInstanceLogger, is_sealed_chapter


def _new_logger(tmp_path):
    """A real AgentInstanceLogger on a fresh log under tmp_path (same shape as the 0473 tests)."""
    log_dir = tmp_path / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    return AgentInstanceLogger('orchestrator', 'Maine', str(log_dir))


def _read_lines(path):
    with open(path, 'r', encoding='utf-8') as f:
        return [ln for ln in f.readlines() if ln.strip()]


# ── seal_current_as_chapter ─────────────────────────────────────────────────

def test_seal_persists_sealed_flag_on_line1(tmp_path):
    """After sealing, on-disk line-1 metadata has sealed=True; path unchanged; handle closed."""
    log = _new_logger(tmp_path)
    original_path = log.log_path
    log.log_message({'role': 'user', 'content': 'hello'})

    returned = log.seal_current_as_chapter(chapter_of='session-xyz')

    assert returned == original_path                       # NO file move — path returned as-is
    assert log.log_path == original_path
    lines = _read_lines(original_path)
    line1 = json.loads(lines[0])
    assert line1['metadata']['sealed'] is True
    assert line1['metadata']['chapter_of'] == 'session-xyz'
    # The message line survived the full-file rewrite unchanged.
    assert json.loads(lines[1])['content'] == 'hello'
    # Handle is closed (flush+close) — _file_handle is None per close().
    assert log._file_handle is None


def test_seal_without_chapter_of(tmp_path):
    """chapter_of is optional: sealed=True is set, chapter_of key absent."""
    log = _new_logger(tmp_path)
    log.seal_current_as_chapter()
    line1 = json.loads(_read_lines(log.log_path)[0])
    assert line1['metadata']['sealed'] is True
    assert 'chapter_of' not in line1['metadata']


# ── rotate_to_new_log ───────────────────────────────────────────────────────

def test_rotate_repoints_writes_working_set_and_syncs_history(tmp_path):
    """Rotate: log_path swapped, new line-1 = new metadata (current_log_path re-asserted),
    working-set lines byte-compatible with a normal log, history reconciled, returns True."""
    log = _new_logger(tmp_path)
    old_path = log.log_path
    log.log_message({'role': 'user', 'content': 'old message'})

    new_path = str(tmp_path / 'logs' / 'orchestrator_Maine_rotated.jsonl')
    working_set = [
        {'role': 'system', 'content': 'SYS\''},
        {'role': 'user', 'content': 'U0', 'timestamp': 'TS_U0'},
        {'role': 'assistant', 'content': 'L2 marker'},
    ]
    new_metadata = copy.deepcopy(log.data['metadata'])     # caller deep-copies the live metadata
    new_metadata['original_log_path'] = old_path
    new_metadata['l2_spine'] = [{'seq': 1, 'file': old_path}]
    new_metadata['current_log_path'] = old_path            # stale on purpose — must be re-asserted

    assert log.rotate_to_new_log(new_path, new_metadata, working_set) is True

    assert log.log_path == new_path
    lines = _read_lines(new_path)
    line1 = json.loads(lines[0])
    assert 'metadata' in line1
    assert line1['metadata']['original_log_path'] == old_path
    assert line1['metadata']['l2_spine'] == [{'seq': 1, 'file': old_path}]
    assert line1['metadata']['current_log_path'] == new_path   # re-asserted
    # The working-set lines match a normal log's line shape byte-for-byte:
    # json.dumps(msg, ensure_ascii=False) + '\n' for the _format_message output.
    for i, msg in enumerate(working_set, start=1):
        assert lines[i] == json.dumps(log.data['history'][i - 1], ensure_ascii=False) + '\n'
        assert json.loads(lines[i])['timestamp']             # _format_message assigned timestamps
    assert json.loads(lines[2])['timestamp'] == 'TS_U0'      # existing timestamp preserved
    # In-memory reconciliation so FINAL_SYNC does not re-log.
    assert log.data['history'] == [json.loads(ln) for ln in lines[1:]]
    assert log._file_history_synced is True
    assert log._initialized is True
    # Old file untouched (no append-through, no move of new content into it).
    assert os.path.exists(old_path)
    assert json.loads(_read_lines(old_path)[0])['metadata'].get('sealed') is None


def test_rotate_returns_false_on_failed_write(tmp_path):
    """A target path that cannot be written (a directory) yields False, not an exception."""
    log = _new_logger(tmp_path)
    blocked = tmp_path / 'logs' / 'blocked_dir'
    blocked.mkdir()
    new_metadata = copy.deepcopy(log.data['metadata'])
    assert log.rotate_to_new_log(str(blocked), new_metadata, [{'role': 'user', 'content': 'x'}]) is False


def test_rotate_failure_rolls_back_to_previous_state(tmp_path):
    """On a failed write the logger must stay on its old log (no half re-point)."""
    log = _new_logger(tmp_path)
    old_path = log.log_path
    old_metadata = log.data['metadata']
    blocked = tmp_path / 'logs' / 'blocked_dir'
    blocked.mkdir()
    new_metadata = copy.deepcopy(old_metadata)

    assert log.rotate_to_new_log(str(blocked), new_metadata, [{'role': 'user', 'content': 'x'}]) is False

    assert log.log_path == old_path
    assert log.data['metadata'] is old_metadata
    assert log.data['metadata']['current_log_path'] == old_path
    assert log._file_history_synced is False


def test_seal_raises_and_rolls_back_when_persist_fails(tmp_path, monkeypatch):
    """If the line-1 persist fails, seal raises and the in-memory flags are rolled back
    (never a half-sealed state: memory says sealed while disk says live)."""
    log = _new_logger(tmp_path)
    log.log_message({'role': 'user', 'content': 'hello'})
    monkeypatch.setattr(log, '_atomic_write_lines', lambda lines: False)

    with pytest.raises(RuntimeError):
        log.seal_current_as_chapter(chapter_of='s1')

    assert 'sealed' not in log.data['metadata']
    assert 'chapter_of' not in log.data['metadata']
    line1 = json.loads(_read_lines(log.log_path)[0])
    assert 'sealed' not in line1['metadata']            # disk stayed unsealed
    assert not os.path.exists(log.log_path + '.lock')   # lock removed even on failure


def test_seal_holds_lock_sibling_during_write(tmp_path, monkeypatch):
    """A <name>.jsonl.lock sibling exists for the duration of the atomic rewrite and is
    removed afterwards (log_retention skips locked files — no mid-seal age-packing)."""
    log = _new_logger(tmp_path)
    lock_path = log.log_path + '.lock'
    observed = {}
    real_write = log._atomic_write_lines

    def spy_write(lines):
        observed['lock_during_write'] = os.path.exists(lock_path)
        return real_write(lines)

    monkeypatch.setattr(log, '_atomic_write_lines', spy_write)
    log.seal_current_as_chapter()

    assert observed['lock_during_write'] is True
    assert not os.path.exists(lock_path)                # removed after success


# ── is_sealed_chapter ───────────────────────────────────────────────────────

def test_is_sealed_chapter_discriminates(tmp_path):
    """True for a sealed file, False for a live file, False for missing/corrupt/empty."""
    log = _new_logger(tmp_path)
    log.log_message({'role': 'user', 'content': 'hi'})
    assert is_sealed_chapter(log.log_path) is False         # live session log

    log.seal_current_as_chapter(chapter_of='s1')
    assert is_sealed_chapter(log.log_path) is True          # sealed chapter

    corrupt = tmp_path / 'corrupt.jsonl'
    corrupt.write_text('{not json\n', encoding='utf-8')
    assert is_sealed_chapter(str(corrupt)) is False

    missing = tmp_path / 'missing.jsonl'
    assert is_sealed_chapter(str(missing)) is False

    empty = tmp_path / 'empty.jsonl'
    empty.write_text('', encoding='utf-8')
    assert is_sealed_chapter(str(empty)) is False


# ── Flag default (BUG_0472 P0: chapter rotation ON by default) ──────────────

def test_flag_defaults_on():
    """LOG_CHAPTERS_ENABLED is True by default (BUG_0472 P0 flipped the default ON)."""
    assert settings.LOG_CHAPTERS_ENABLED is True


def test_primitives_have_only_the_gated_production_caller():
    """The 3 primitives appear ONLY at their definitions, the gated P2 wiring, and tests.

    BUG_0472 P0 shipped the primitives unwired; P2 wires them into ``compression/core.py``
    behind ``settings.LOG_CHAPTERS_ENABLED``. This guard keeps the call surface pinned to
    that one gated site so a stray ungated caller cannot silently alter flag-OFF behavior.
    """
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    symbols = ('seal_current_as_chapter', 'rotate_to_new_log', 'is_sealed_chapter')
    definition_home = os.path.normpath('agent_cascade/logger/agent_instance_logger.py')
    wiring_home = os.path.normpath('agent_cascade/compression/core.py')
    allowed = {definition_home, wiring_home}
    offenders = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in ('.git', 'node_modules', '__pycache__', '.venv')]
        for name in filenames:
            if not name.endswith('.py'):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, repo_root)
            if rel.replace('\\', '/').startswith('tests/'):
                continue                                    # tests are expected callers
            if os.path.normpath(rel) in allowed:
                continue                                    # definitions + the one gated wiring site
            try:
                with open(full, 'r', encoding='utf-8', errors='ignore') as f:
                    text = f.read()
            except OSError:
                continue
            for sym in symbols:
                if sym in text:
                    offenders.append(f'{rel}: {sym}')
    assert not offenders, f'unexpected production callers found: {offenders}'

    # The wiring site must actually branch on the default-OFF flag.
    with open(os.path.join(repo_root, wiring_home), 'r', encoding='utf-8') as f:
        wiring = f.read()
    assert 'settings.LOG_CHAPTERS_ENABLED' in wiring
    assert '_rotate_chaptered_log(' in wiring
