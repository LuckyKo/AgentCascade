"""BUG_0477: import a session log from ANY path on disk (not only the server's log folder).

The server already accepted arbitrary paths (``handle_load_session`` →
``load_session_from_log``); the bottleneck was the UI, which only listed ``/api/sessions``.
These tests cover the new seams and the failure contract:

  * UI wiring: ``#importPathInput`` / ``#importPathUseBtn`` feed the SAME
    ``state.selectedImportPath`` the session list feeds, and both import buttons still send
    ``load_session``.
  * ``SessionIOMixin.missing_log_path_error`` rejects a path-like-but-missing input BEFORE the
    handler parks the active stack — a typo must not snapshot the live session.
  * ``load_session_from_log`` names an existing non-log file explicitly instead of returning
    the vague "no valid messages" text.
"""

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cascade import settings
from agent_cascade import ws_handlers as wh
from agent_cascade.pool.session_io import SessionIOMixin
from agent_cascade.ws_handlers import MsgType, WsEnvelope, WsMessageHandler

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_JS = REPO_ROOT / 'web_ui' / 'app.js'
INDEX_HTML = REPO_ROOT / 'web_ui' / 'index.html'
STYLES_CSS = REPO_ROOT / 'web_ui' / 'styles.css'


# ── doubles ──────────────────────────────────────────────────────────────────

class _PathPool(SessionIOMixin):
    """Minimal pool: REAL path resolution, recording load seam, one live root."""

    def __init__(self, workspace: Path):
        self._logger = SimpleNamespace(workspace_dir=workspace)
        self.instances = {'Main': SimpleNamespace(parent_instance=None)}
        self.loaded = []
        self.get_instance = lambda name: self.instances.get(name) or SimpleNamespace()

    def load_session_from_log(self, log_input, **kwargs):
        self.loaded.append(log_input)
        return 'loaded'


def _make_handler(pool, session_name='Main'):
    """WsMessageHandler via __new__ with only the attrs handle_load_session touches."""
    h = WsMessageHandler.__new__(WsMessageHandler)
    broadcasts = []

    async def broadcast_fn(msg, *a, **kw):
        broadcasts.append(msg)

    async def _noop_async(*a, **kw):
        return None

    h.agent_pool = pool
    h.session = {'session_name': session_name}
    h.broadcast_fn = broadcast_fn
    h._broadcast = _noop_async
    h._broadcast_stacks = _noop_async
    h._stop_generation = lambda: None
    h._signal_stop = lambda: None
    h._is_generating = lambda: False
    h._session_lock = threading.RLock()
    return h, broadcasts


def _write_log(path: Path, instance_name: str) -> Path:
    path.write_text(json.dumps({'metadata': {'instance_name': instance_name}}) + '\n',
                    encoding='utf-8')
    return path


# ── UI wiring (static) ───────────────────────────────────────────────────────

class TestImportPathUiWiring:

    def test_index_has_path_entry(self):
        html = INDEX_HTML.read_text(encoding='utf-8')
        for dom_id in ('importPathInput', 'importPathUseBtn', 'importPathStatus'):
            assert f'id="{dom_id}"' in html, f'missing id {dom_id} in index.html'

    def test_app_js_feeds_the_same_selection_as_the_list(self):
        js = APP_JS.read_text(encoding='utf-8')
        assert 'function setImportPath(' in js, 'missing setImportPath helper'
        assert 'function applyImportPathInput(' in js, 'missing applyImportPathInput helper'
        assert "$('#importPathInput')" in js, 'typed path input is not read'
        assert "$('#importPathUseBtn')" in js, '"Use path" button is not wired'
        assert "state.selectedImportPath = (path || '').trim();" in js, \
            'typed path must feed state.selectedImportPath'
        assert "item.addEventListener('click', () => setImportPath(item.dataset.path))" in js, \
            'listed rows must use the same selection setter (single source of truth)'
        assert "type: 'load_session'" in js, 'import must still send load_session'

    def test_styles_present(self):
        css = STYLES_CSS.read_text(encoding='utf-8')
        assert '.import-path-row {' in css, 'missing .import-path-row style'
        assert '.import-path-status {' in css, 'missing .import-path-status style'


# ── pre-flight: missing path ─────────────────────────────────────────────────

class TestMissingPathPreflight:

    def test_missing_path_returns_actionable_error(self, tmp_path):
        pool = _PathPool(tmp_path)
        missing = tmp_path / 'nope.jsonl'
        err = pool.missing_log_path_error(str(missing))
        assert err == f'Error: Log file not found: {missing}'

    def test_existing_file_passes(self, tmp_path):
        pool = _PathPool(tmp_path)
        log = _write_log(tmp_path / 'ok.jsonl', 'X')
        assert pool.missing_log_path_error(str(log)) is None

    def test_inline_json_is_not_treated_as_a_path(self, tmp_path):
        pool = _PathPool(tmp_path)
        assert pool.missing_log_path_error('[]') is None

    def test_relative_path_resolves_against_workspace(self, tmp_path):
        pool = _PathPool(tmp_path)
        (tmp_path / 'rel.jsonl').write_text('', encoding='utf-8')
        assert pool.missing_log_path_error('rel.jsonl') is None


# ── handler: reject before parking ───────────────────────────────────────────

class TestHandlerPreflight:

    def test_missing_path_errors_without_parking(self, tmp_path, monkeypatch):
        parks = []
        monkeypatch.setattr('agent_cascade.snapshot.park_active_stack',
                            lambda *a, **kw: parks.append(kw))
        pool = _PathPool(tmp_path)
        h, broadcasts = _make_handler(pool)

        asyncio.run(h.handle_load_session({
            'path': str(tmp_path / 'typo.jsonl'), 'mode': 'replace'}))

        errors = [b for b in broadcasts if b.get(WsEnvelope.TYPE) == MsgType.ERROR]
        assert len(errors) == 1, f'expected exactly one error frame, got {broadcasts}'
        assert 'Log file not found' in errors[0][WsEnvelope.MESSAGE]
        assert parks == [], 'a typo must not park the live stack'
        assert pool.loaded == [], 'the load seam must not be reached'

    def test_valid_path_still_loads_and_parks(self, tmp_path, monkeypatch):
        parks = []
        monkeypatch.setattr('agent_cascade.snapshot.park_active_stack',
                            lambda *a, **kw: parks.append(kw))
        monkeypatch.setattr(wh, '_clear_caches_safely', lambda: None)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', False)

        log = _write_log(tmp_path / 'session.jsonl', 'Imported')
        pool = _PathPool(tmp_path)
        h, broadcasts = _make_handler(pool)

        asyncio.run(h.handle_load_session({'path': str(log), 'mode': 'replace'}))

        assert pool.loaded == [str(log)], 'a real path must reach load_session_from_log'
        assert parks, 'replace still parks the outgoing stack for a real path'
        assert not [b for b in broadcasts if b.get(WsEnvelope.TYPE) == MsgType.ERROR]


# ── import clears the swap latch (stranded-session fix) ─────────────────────
#
# handle_load_session parks the live stack (park_active_stack, trigger='import') which
# SETS the swap latch, then calls register_active_stack — which, unlike boot's
# activate_stack, does NOT clear the latch. Left set, the imported root's turn-boundary
# gate (run_loop.py) breaks on every turn and the session is stranded until a full
# restart. handle_new_session clears the latch; import must too.

class TestImportClearsSwapLatch:

    def test_import_clears_pending_swap_latch(self, tmp_path, monkeypatch):
        import agent_cascade.snapshot as snapshot
        import agent_cascade.session_state_store as sss
        log = _write_log(tmp_path / 'session.jsonl', 'Imported')
        pool = _PathPool(tmp_path)
        pool._pending_swap_event = threading.Event()
        # park (called by the handler) sets the latch, as the real park_active_stack does
        monkeypatch.setattr(snapshot, 'park_active_stack',
                           lambda p, **kw: p._pending_swap_event.set())
        monkeypatch.setattr(snapshot, 'register_active_stack', lambda *a, **kw: None)
        monkeypatch.setattr(sss, 'save_session_name', lambda *a, **kw: None)
        monkeypatch.setattr(wh, '_clear_caches_safely', lambda: None)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)

        h, _ = _make_handler(pool)
        asyncio.run(h.handle_load_session({'path': str(log), 'mode': 'replace'}))

        assert pool._pending_swap_event.is_set() is False, \
            'import must clear the swap latch, else the imported root strands on every turn'

    def test_import_without_latch_attr_is_noop(self, tmp_path, monkeypatch):
        """A pool double with no latch attr must not crash the handler (getattr guard)."""
        import agent_cascade.snapshot as snapshot
        import agent_cascade.session_state_store as sss
        log = _write_log(tmp_path / 'session.jsonl', 'Imported')
        pool = _PathPool(tmp_path)  # no _pending_swap_event attr
        monkeypatch.setattr(snapshot, 'park_active_stack', lambda *a, **kw: None)
        monkeypatch.setattr(snapshot, 'register_active_stack', lambda *a, **kw: None)
        monkeypatch.setattr(sss, 'save_session_name', lambda *a, **kw: None)
        monkeypatch.setattr(wh, '_clear_caches_safely', lambda: None)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)

        h, _ = _make_handler(pool)
        asyncio.run(h.handle_load_session({'path': str(log), 'mode': 'replace'}))
        assert pool.loaded == [str(log)]


# ── load_session_from_log: existing-but-invalid file message ─────────────────

class TestInvalidLogMessage:

    def test_existing_non_log_file_is_named(self, tmp_path):
        from agent_cascade.agent_pool import AgentPool

        pool = AgentPool({'model': 'qwen/qwen3-4b',
                          'model_server': 'http://127.0.0.1:1234/v1',
                          'api_key': 'EMPTY',
                          'model_type': 'qwenvl_oai'})
        junk = tmp_path / 'not-a-log.jsonl'
        junk.write_text('hello\n', encoding='utf-8')

        status = pool.load_session_from_log(str(junk))

        assert status.startswith('Error: Not a valid AC session log'), status
        assert str(junk) in status, 'the offending path must be in the message'
