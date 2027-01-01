"""Tests for the ComfyUI MUSIC path (YuE2) — media_gen increment 2, build step 7.

Driven through the public entries only: ``ComfyUIBackend.preflight`` / ``.run``
and ``MediaGen.call``. The ComfyUI server is an HTTP boundary (``httpx`` with a
``MockTransport``); workflow loading / music injection run for real against a
tmp workflow file. The two-field injection (``style`` + ``lyrics`` to every
YuE2 text node, seed still injected), output extraction, /view fetch, disk
fallback, save-ext plumbing, and VRAM slotting are all observed as public
outputs (``req.prepared``, returned bytes/ext, raised errors, boundary order).
"""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

import httpx

from agent_cascade.media_gen_config import invalidate_media_gen_config
from agent_cascade.tools.media_gen import MediaGen
from agent_cascade.tools.media_backends.base import MediaRequest
from agent_cascade.tools.media_backends.comfyui import ComfyUIBackend
from agent_cascade.utils.media_utils import save_media_to_media


@pytest.fixture(autouse=True)
def _bust_config_cache():
    invalidate_media_gen_config()
    yield
    invalidate_media_gen_config()


# ── helpers ──────────────────────────────────────────────────────────────────

def _music_cfg(**over):
    cfg = {
        'comfyui': {
            'url': 'http://127.0.0.1:8188',
            'workflow_dir': r'C:\workflows',
            'default_workflow': r'C:\workflows\yue2_full.json',
            'output_dir': r'C:\comfyui_out',
            'timeout': 600,
            'media_types': {'image': [], 'video': [], 'audio': ['yue2_full']},
        },
        'sdcpp': {'binary': r'C:\bin\sd-cli.exe', 'media_types': {'image': []}},
    }
    cfg.update(over)
    return cfg


def _req(**over):
    req = MediaRequest(
        media_type='', backend_id='', config_name=None,
        prompt='violin with girl singing jpop anime', negative_prompt='',
        config=_music_cfg(), agent_pool=None,
    )
    for k, v in over.items():
        setattr(req, k, v)
    return req


def _fake_instance():
    inst = MagicMock()
    inst._last_endpoint_config = {
        'state_save_enabled': True,
        'api_base': 'http://localhost:1234',
        'model': 'test-model',
    }
    inst._state_label = None
    return inst


# A faithful fragment of yue2_full.json (the nodes the injection touches).
_YUE2_WF = {
    '8': {'inputs': {'seed': 7, 'steps': 32, 'cfg': 1, 'sampler_name': 'dpm_2',
                     'scheduler': 'sgm_uniform', 'denoise': 1,
                     'model': ['15', 0], 'positive': ['22', 0],
                     'negative': ['22', 0], 'latent_image': ['5', 0]},
          'class_type': 'KSampler'},
    '10': {'inputs': {'filename_prefix': 'audio/YuE2', 'format': 'flac',
                      'audio': ['17', 0]}, 'class_type': 'SaveAudioAdvanced'},
    '22': {'inputs': {'style': 'OLD STYLE', 'lyrics': 'OLD LYRICS',
                      'abc': ['14', 0], 'seed': 17, 'mode': 'full',
                      'max_duration': 360, 'temperature': 1, 'top_p': 0.95,
                      'top_k': 100, 'repetition_penalty': 1.2, 'cfg_scale': 1,
                      'clip': ['15', 1]}, 'class_type': 'YuE2GenerateMusic'},
    '23': {'inputs': {'style': 'OLD STYLE', 'lyrics': 'OLD LYRICS',
                      'seed': 10, 'mode': 'full', 'max_abc_tokens': 8192,
                      'temperature': 0.7, 'top_p': 0.9, 'top_k': 30,
                      'repetition_penalty': 1.005, 'penalty_window': 100,
                      'clip': ['15', 1]}, 'class_type': 'YuE2GenerateABC'},
}

_REAL_HTTPX_CLIENT = httpx.Client


def _client_factory(handler):
    """HTTP boundary: every httpx.Client built by the backend uses `handler`.

    Uses the captured real class: patching ``comfyui.httpx.Client`` patches the
    shared ``httpx`` module, so calling ``httpx.Client`` inside the factory
    would recurse into the patch.
    """
    return lambda *args, **kwargs: _REAL_HTTPX_CLIENT(
        transport=httpx.MockTransport(handler))


def _server_req(workflow=None, output_dir=r'C:\does\not\exist',
                url='http://127.0.0.1:8188', timeout=10):
    """A request already through preflight: the disk-save output contract."""
    req = MediaRequest(backend_id='comfyui')
    req.prepared = {
        'fetch': 'server_file', 'url': url,
        'workflow': _YUE2_WF if workflow is None else workflow,
        'output_dir': output_dir, 'timeout': timeout,
    }
    return req


def _run_with_http(req, handler):
    patches = [patch('agent_cascade.tools.media_backends.comfyui.httpx.Client',
                     _client_factory(handler)),
               patch('agent_cascade.tools.media_backends.comfyui.time.sleep')]
    for p in patches:
        p.start()
    try:
        return ComfyUIBackend().run(req)
    finally:
        for p in reversed(patches):
            p.stop()


def _completed_empty(request):
    if request.url.path == '/prompt':
        return httpx.Response(200, json={'prompt_id': 'pid-1'})
    if request.url.path.startswith('/history/'):
        return httpx.Response(200, json={
            'pid-1': {'status': {'completed': True}, 'outputs': {}}})
    return httpx.Response(404)


def _write_workflow(tmp_path, workflow, name='yue2_full.json'):
    path = tmp_path / name
    path.write_text(json.dumps(workflow), encoding='utf-8')
    return path


def _preflight_req(tmp_path, workflow, overrides=None, **cfg_over):
    """Preflight a real tmp workflow file; returns (req, workflow_path)."""
    path = _write_workflow(tmp_path, workflow)
    cfg = _music_cfg()
    cfg['comfyui'] = {**cfg['comfyui'], 'workflow_dir': str(tmp_path),
                      'default_workflow': str(path), 'output_dir': str(tmp_path)}
    cfg['comfyui'].update(cfg_over)
    req = _req(config_name=str(path), backend_id='comfyui', config=cfg,
               overrides=overrides or {})
    return req, path


def _do_preflight(req):
    with patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'):
        ComfyUIBackend().preflight(req)
    return req


# ── the two-field injection (the core contract), via preflight ───────────────

class TestMusicInjection:
    def test_inject_writes_style_and_lyrics_to_both_nodes(self, tmp_path):
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)),
                                overrides={'style': 'lo-fi synthwave, warm pads',
                                           'lyrics': '[verse]\nsunny day\nsunny day',
                                           'seed': 42})
        _do_preflight(req)
        # BOTH YuE2 text nodes updated (22 and 23).
        assert req.prepared['workflow']['22']['inputs']['style'] == 'lo-fi synthwave, warm pads'
        assert req.prepared['workflow']['22']['inputs']['lyrics'] == '[verse]\nsunny day\nsunny day'
        assert req.prepared['workflow']['23']['inputs']['style'] == 'lo-fi synthwave, warm pads'
        assert req.prepared['workflow']['23']['inputs']['lyrics'] == '[verse]\nsunny day\nsunny day'
        # Seed STILL injected into KSampler node 8 AND the per-node seeds.
        assert req.prepared['workflow']['8']['inputs']['seed'] == 42
        assert req.prepared['workflow']['22']['inputs']['seed'] == 42
        assert req.prepared['workflow']['23']['inputs']['seed'] == 42
        assert req.media_type == 'audio'

    def test_inject_skips_prompt_placement(self, tmp_path):
        # No CLIPTextEncode nodes exist; the music branch never raises and
        # never looks for a prompt slot. seed absent -> no seed fields touched.
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)))
        _do_preflight(req)
        assert req.prepared['workflow']['8']['inputs']['seed'] == 7
        assert req.prepared['workflow']['22']['inputs']['style'] == req.prompt

    def test_inject_only_touches_declared_fields(self, tmp_path):
        # A node without a 'style' key is not given one.
        wf = json.loads(json.dumps(_YUE2_WF))
        wf['23']['inputs'].pop('style')
        req, _ = _preflight_req(tmp_path, wf,
                                overrides={'style': 's', 'lyrics': 'l'})
        _do_preflight(req)
        assert 'style' not in req.prepared['workflow']['23']['inputs']
        assert req.prepared['workflow']['22']['inputs']['style'] == 's'

    def test_find_save_node_prefix_audio(self, tmp_path):
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)))
        _do_preflight(req)
        assert req.prepared['filename_prefix'] == 'audio/YuE2'
        assert req.prepared['fetch'] == 'server_file'


# ── preflight: music uses the music path, not _inject_params ─────────────────

class TestMusicPreflight:
    def test_preflight_uses_music_injection(self, tmp_path):
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)),
                                overrides={'style': 'dark synth',
                                           'lyrics': '[verse]\nla la', 'seed': 99})
        _do_preflight(req)
        assert req.prepared['workflow']['22']['inputs']['style'] == 'dark synth'
        assert req.prepared['workflow']['22']['inputs']['lyrics'] == '[verse]\nla la'
        assert req.prepared['workflow']['8']['inputs']['seed'] == 99
        assert req.prepared['fetch'] == 'server_file'
        assert req.prepared['filename_prefix'] == 'audio/YuE2'

    def test_preflight_prompt_doubles_as_style(self, tmp_path):
        # No explicit style override -> prompt is used as the style.
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)),
                                overrides={'lyrics': '[verse]\nhi'})
        _do_preflight(req)
        assert req.prepared['workflow']['22']['inputs']['style'] == req.prompt

    def test_music_rejects_reference_file(self, tmp_path):
        # Music has no LoadImage / voice-cloning seam; reference_file is ignored
        # (not wired), and must not crash.
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)))
        req.reference_file = r'C:\x\ref.wav'
        _do_preflight(req)
        # No LoadImage wiring attempted (music branch skips it).
        assert '97' not in req.prepared['workflow']

    def test_preflight_warns_when_lyrics_omitted(self, tmp_path):
        # prompt-only (no overrides.lyrics): still succeeds (style-only), but the
        # silent-drop is made visible via a logger warning.
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)))
        with patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'), \
             patch('agent_cascade.tools.media_backends.comfyui.logger') as lg:
            ComfyUIBackend().preflight(req)
        lg.warning.assert_called_once()
        assert 'no lyrics were provided' in lg.warning.call_args[0][0]
        # style came from the prompt; lyrics left untouched.
        assert req.prepared['workflow']['22']['inputs']['style'] == req.prompt
        assert req.prepared['workflow']['22']['inputs']['lyrics'] == 'OLD LYRICS'

    def test_preflight_writes_lyrics_to_both_nodes(self, tmp_path):
        # WITH overrides.lyrics -> lyrics written to BOTH YuE2 text nodes (22 + 23).
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_YUE2_WF)),
                                overrides={'style': 'dark synth',
                                           'lyrics': '[verse]\nla la'})
        _do_preflight(req)
        assert req.prepared['workflow']['22']['inputs']['lyrics'] == '[verse]\nla la'
        assert req.prepared['workflow']['23']['inputs']['lyrics'] == '[verse]\nla la'


# ── output extraction (audio, runtime ext), via run() disk fallback ──────────

class TestMusicExtraction:
    def test_find_newest_audio(self, tmp_path):
        out = tmp_path / 'audio'
        out.mkdir()
        (out / 'YuE2_0001_.flac').write_bytes(b'flac-bytes')
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert res.data == b'flac-bytes'
        assert res.ext == 'flac'


# ── audio via /view from history (the fix; no disk pre-creation) ─────────────

class TestMusicViewFetch:
    """Regression guard: audio is fetched via /view from the history entry.

    FAILS on the pre-fix code (disk-scan only): no file is pre-created on disk, so
    the old code would raise 'no output file was found'.
    """

    def test_audio_via_view(self):
        captured = []

        def handler(request: httpx.Request):
            captured.append(request)
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'10': {'audio': [
                                  {'filename': 'YuE2_0001_.flac',
                                   'subfolder': 'audio', 'type': 'temp'}]}}}})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'flac-bytes')
            return httpx.Response(404)

        res = _run_with_http(_server_req(), handler)
        assert (res.data, res.ext) == (b'flac-bytes', 'flac')
        views = [r for r in captured if r.url.path == '/view']
        assert len(views) == 1
        assert views[0].url.params['filename'] == 'YuE2_0001_.flac'
        assert views[0].url.params['subfolder'] == 'audio'
        # 'temp' (not the 'output' default) proves the type is read from history.
        assert views[0].url.params['type'] == 'temp'

    def test_audio_fallback_disk_when_history_empty(self, tmp_path):
        out = tmp_path / 'audio'
        out.mkdir()
        (out / 'YuE2_0001_.flac').write_bytes(b'disk-flac')
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert (res.data, res.ext) == (b'disk-flac', 'flac')


# ── extension plumbing (Fix B): save_media_to_media honours a real ext ──────

class TestSaveMediaExtPlumbing:
    def _redirect_media_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            'agent_cascade.utils.media_utils._get_type_dir',
            lambda kind: str(tmp_path),
        )

    def test_save_honors_flac_hint(self, tmp_path, monkeypatch):
        self._redirect_media_dir(monkeypatch, tmp_path)
        p = save_media_to_media(b'flac-bytes', 'audio', ext='flac')
        assert p.endswith('.flac')
        assert 'aud_' in os.path.basename(p)

    def test_save_music_honors_flac_hint(self, tmp_path, monkeypatch):
        # music shares the audio dir but must keep the real extension too.
        self._redirect_media_dir(monkeypatch, tmp_path)
        p = save_media_to_media(b'flac-bytes', 'music', ext='flac')
        assert p.endswith('.flac')
        assert 'aud_' in os.path.basename(p)

    def test_save_unknown_ext_falls_back(self, tmp_path, monkeypatch):
        self._redirect_media_dir(monkeypatch, tmp_path)
        p = save_media_to_media(b'x', 'audio', ext='exe;drop')
        assert p.endswith('.mp3')  # unknown -> per-type default, never arbitrary

    def test_save_empty_ext_falls_back(self, tmp_path, monkeypatch):
        self._redirect_media_dir(monkeypatch, tmp_path)
        p = save_media_to_media(b'x', 'audio')  # no hint -> default
        assert p.endswith('.mp3')


# ── end-to-end music call: real submit->poll->/view, saved as .flac ────────────

class TestMusicEndToEndView:
    def test_end_to_end_music_saves_flac(self, tmp_path):
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        tool.agent_pool.get_instance.return_value = inst
        order = []
        workflow_path = _write_workflow(tmp_path, json.loads(json.dumps(_YUE2_WF)))
        cfg = _music_cfg()
        cfg['comfyui'] = {**cfg['comfyui'], 'workflow_dir': str(tmp_path),
                          'default_workflow': str(workflow_path),
                          'output_dir': str(tmp_path)}

        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                order.append('run')
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'10': {'audio': [
                                  {'filename': 'YuE2_0001_.flac',
                                   'subfolder': 'audio', 'type': 'output'}]}}}})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'flac-bytes')
            return httpx.Response(404)

        def _save(i):
            order.append('save')
            i._state_label = 'test-model'
            return True

        def _unload(base):
            order.append('unload')
            return True

        with patch('agent_cascade.tools.media_gen._get_media_gen_config',
                   return_value=cfg), \
             patch('agent_cascade.tools.media_backends.comfyui.httpx.Client',
                   _client_factory(handler)), \
             patch('agent_cascade.tools.media_backends.comfyui.time.sleep'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'), \
             patch('agent_cascade.tools.media_gen.save_media_to_media',
                   return_value='/tmp/media/aud_test.flac'), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
             patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
             patch('agent_cascade.state_ops.restore_held_slot_state',
                   side_effect=lambda *a, **k: order.append('restore')):
            result = tool.call({'prompt': 'synth', 'backend': 'comfyui',
                                'config': str(workflow_path),
                                'overrides': {'style': 'synth',
                                              'lyrics': '[verse]\nla'}},
                               agent_instance_name='test-model')

        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].audio.endswith('.flac')
        assert 'backend=comfyui' in result[1].text


# ── VRAM slotting for the music path ─────────────────────────────────────────

class TestMusicVRAM:
    def test_order_save_unload_run_restore(self, tmp_path):
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        tool.agent_pool.get_instance.return_value = inst
        order = []
        out = tmp_path / 'audio'
        out.mkdir()
        (out / 'YuE2_0001_.flac').write_bytes(b'flac')
        workflow_path = _write_workflow(tmp_path, json.loads(json.dumps(_YUE2_WF)))
        cfg = _music_cfg()
        cfg['comfyui'] = {**cfg['comfyui'], 'workflow_dir': str(tmp_path),
                          'default_workflow': str(workflow_path),
                          'output_dir': str(tmp_path)}

        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                order.append('run')
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True}, 'outputs': {}}})
            return httpx.Response(404)

        def _save(i):
            order.append('save')
            i._state_label = 'test-model'
            return True

        def _unload(base):
            order.append('unload')
            return True

        with patch('agent_cascade.tools.media_gen._get_media_gen_config',
                   return_value=cfg), \
             patch('agent_cascade.tools.media_backends.comfyui.httpx.Client',
                   _client_factory(handler)), \
             patch('agent_cascade.tools.media_backends.comfyui.time.sleep'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'), \
             patch('agent_cascade.tools.media_gen.save_media_to_media',
                   return_value='/tmp/media/m.flac'), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
             patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
             patch('agent_cascade.state_ops.restore_held_slot_state',
                   side_effect=lambda *a, **k: order.append('restore')):
            result = tool.call({'prompt': 'synth', 'backend': 'comfyui',
                                'config': str(workflow_path),
                                'overrides': {'style': 'synth',
                                              'lyrics': '[verse]\nla'}},
                               agent_instance_name='test-model')

        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].audio == '/tmp/media/m.flac'
        assert 'backend=comfyui' in result[1].text
