"""Tests for the ComfyUI VIDEO path (media_gen increment 2, build step 5).

Driven through the public entries only: ``ComfyUIBackend.preflight`` / ``.run``
and ``MediaGen.call``. The ComfyUI server is an HTTP boundary (``httpx`` with a
``MockTransport``); workflow loading / prompt injection run for real against a
tmp workflow file. Disk extraction, cancel, dead-server fail-fast, /view fetch,
preflight output contract, and VRAM slotting are all observed as public outputs
(returned bytes/ext, ``req.prepared``, raised errors, boundary call order).

The LIVE WAN integration run is gated on AGENT_CASCADE_RUN_LOCAL_TESTS=1 and is
otherwise SKIPPED — a real generation is a separate verification, not part of the
mocked unit suite.
"""

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import httpx

from agent_cascade.media_gen_config import invalidate_media_gen_config
from agent_cascade.tools.media_gen import MediaGen
from agent_cascade.tools.media_backends import resolve_backend
from agent_cascade.tools.media_backends.base import MediaRequest, MediaGenCancelled
from agent_cascade.tools.media_backends.comfyui import (
    ComfyUIBackend,
    MAX_CONSECUTIVE_ERRORS,
)


@pytest.fixture(autouse=True)
def _bust_config_cache():
    invalidate_media_gen_config()
    yield
    invalidate_media_gen_config()


# ── helpers ──────────────────────────────────────────────────────────────────

def _video_cfg(**over):
    cfg = {
        'comfyui': {
            'url': 'http://127.0.0.1:8188',
            'workflow_dir': r'C:\workflows',
            'default_workflow': r'C:\workflows\video_wan2_2_14B_i2v.json',
            'output_dir': r'C:\comfyui_out',
            'timeout': 600,
            'media_types': {'image': [], 'video': ['video_wan2_2_14B_i2v'],
                            'audio': []},
        },
        'sdcpp': {'binary': r'C:\bin\sd-cli.exe', 'media_types': {'image': []}},
    }
    cfg.update(over)
    return cfg


def _req(**over):
    req = MediaRequest(
        media_type='', backend_id='', config_name=None,
        prompt='the camera orbits around the face', negative_prompt='',
        config=_video_cfg(), agent_pool=None,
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


# A minimal API-format WAN workflow fragment for injection tests.
_WAN_WF = {
    '97': {'inputs': {'image': 'Anima_00001_.png'}, 'class_type': 'LoadImage'},
    '108': {'inputs': {'filename_prefix': 'video/Wan2.2_i2v', 'format': 'auto',
                       'video': ['129_170', 0]}, 'class_type': 'SaveVideo'},
    '129_93': {'inputs': {'text': 'orig', 'clip': ['129_84', 0]},
               'class_type': 'CLIPTextEncode', '_meta': {'title': 'CLIP Text Encode (Positive Prompt)'}},
    '129_89': {'inputs': {'text': 'orig neg', 'clip': ['129_84', 0]},
               'class_type': 'CLIPTextEncode', '_meta': {'title': 'CLIP Text Encode (Negative Prompt)'}},
    '129_98': {'inputs': {'width': 640, 'height': 640, 'length': ['129_163', 1],
                          'batch_size': 1, 'positive': ['129_93', 0],
                          'negative': ['129_89', 0], 'start_image': ['97', 0]},
               'class_type': 'WanImageToVideo'},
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


def _server_req(workflow=None, output_dir=r'C:\does\not\exist', url='http://127.0.0.1:8188',
                timeout=10, pool=None, instance_name=None):
    """A request already through preflight: the disk-save output contract."""
    req = MediaRequest(backend_id='comfyui')
    req.prepared = {
        'fetch': 'server_file', 'url': url,
        'workflow': _WAN_WF if workflow is None else workflow,
        'output_dir': output_dir, 'timeout': timeout,
    }
    req.agent_pool = pool
    req.agent_instance_name = instance_name
    return req


def _run_with_http(req, handler, sleep=True):
    patches = [patch('agent_cascade.tools.media_backends.comfyui.httpx.Client',
                     _client_factory(handler))]
    if sleep:
        patches.append(patch('agent_cascade.tools.media_backends.comfyui.time.sleep'))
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


def _write_workflow(tmp_path, workflow, name='video.json'):
    path = tmp_path / name
    path.write_text(json.dumps(workflow), encoding='utf-8')
    return path


def _preflight_req(tmp_path, workflow, **cfg_over):
    """Preflight a real tmp workflow file; returns (req, workflow_path)."""
    path = _write_workflow(tmp_path, workflow)
    cfg = _video_cfg()
    cfg['comfyui'] = {**cfg['comfyui'], 'workflow_dir': str(tmp_path),
                      'default_workflow': str(path)}
    cfg['comfyui'].update(cfg_over)
    req = _req(config_name=str(path), backend_id='comfyui', media_type='video',
               config=cfg)
    return req, path


# ── extraction logic, observed through preflight / run() ─────────────────────

class TestVideoExtraction:
    def test_save_node_prefix_via_preflight(self, tmp_path):
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_WAN_WF)))
        with patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'):
            ComfyUIBackend().preflight(req)
        assert req.prepared['filename_prefix'] == 'video/Wan2.2_i2v'

    def test_save_node_prefix_vhs_via_preflight(self, tmp_path):
        wf = json.loads(json.dumps(_WAN_WF))
        wf['108'] = {'inputs': {'filename_prefix': 'luckyw/Video/2026-12-14/x',
                                'format': 'video/h265-mp4'},
                     'class_type': 'VHS_VideoCombine'}
        req, _ = _preflight_req(tmp_path, wf)
        with patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'):
            ComfyUIBackend().preflight(req)
        assert req.prepared['filename_prefix'] == 'luckyw/Video/2026-12-14/x'

    def test_disk_fallback_subfolder_prefix(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.mp4').write_bytes(b'disk-video')
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert res.data == b'disk-video'
        assert res.ext == 'mp4'

    def test_disk_fallback_bare_prefix(self, tmp_path):
        wf = {'108': {'inputs': {'filename_prefix': 'plain'},
                      'class_type': 'SaveVideo'}}
        (tmp_path / 'plain_0001_.mp4').write_bytes(b'bare-video')
        res = _run_with_http(_server_req(workflow=wf, output_dir=str(tmp_path)),
                             _completed_empty)
        assert res.data == b'bare-video'
        assert res.ext == 'mp4'

    def test_disk_fallback_picks_newest_by_mtime(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        old = out / 'Wan2.2_i2v_0001_.mp4'
        old.write_bytes(b'old')
        new = out / 'Wan2.2_i2v_0002_.mp4'
        new.write_bytes(b'new-video-bytes')
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert res.data == b'new-video-bytes'
        assert res.ext == 'mp4'

    def test_disk_fallback_runtime_ext(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.webm').write_bytes(b'webm-bytes')
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert res.data == b'webm-bytes'
        assert res.ext == 'webm'

    def test_disk_fallback_none_when_dir_missing(self, tmp_path):
        with pytest.raises(RuntimeError) as e:
            _run_with_http(_server_req(output_dir=str(tmp_path / 'nope')),
                           _completed_empty)
        assert 'no output file was found' in str(e.value)

    def test_disk_fallback_none_when_no_match(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'other.mp4').write_bytes(b'x')
        with pytest.raises(RuntimeError) as e:
            _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert 'no output file was found' in str(e.value)


# ── full submit→poll→extract with mocked httpx, through run() ────────────────

class TestVideoGenerateToFile:
    def test_run_reads_written_file(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.mp4').write_bytes(b'generated-video')
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert res.data == b'generated-video'
        assert res.ext == 'mp4'

    def test_run_no_output_raises(self, tmp_path):
        with pytest.raises(RuntimeError) as e:
            _run_with_http(_server_req(output_dir=str(tmp_path / 'empty')),
                           _completed_empty)
        assert 'no output file was found' in str(e.value)

    def test_run_no_save_node_raises(self):
        wf = {'1': {'inputs': {}, 'class_type': 'KSampler'}}
        with pytest.raises(RuntimeError) as e:
            _run_with_http(_server_req(workflow=wf), _completed_empty)
        assert 'No video/audio save node' in str(e.value)


# ── cooperative cancel + dead-server fail-fast in the poll loop ──────────────

class TestVideoCancelAndDeadServerFastFail:
    def test_run_cancelled_after_submit(self):
        paths = []

        def handler(request: httpx.Request):
            paths.append(request.url.path)
            return httpx.Response(200, json={'prompt_id': 'pid-1'})

        pool = SimpleNamespace(has_terminate_tools_requested=lambda name: True)
        with pytest.raises(MediaGenCancelled):
            _run_with_http(_server_req(pool=pool, instance_name='instX'), handler)
        assert paths == []  # pre-submit gate: cancelled before any HTTP

    def test_run_dead_server_fails_fast(self):
        attempts = {'n': 0}

        def dead(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            attempts['n'] += 1
            raise httpx.ConnectError('connection refused')

        with pytest.raises(RuntimeError) as e:
            _run_with_http(_server_req(), dead)
        assert 'became unreachable mid-render' in str(e.value)
        assert 'server likely died' in str(e.value)
        assert attempts['n'] == MAX_CONSECUTIVE_ERRORS

    def test_run_transient_error_resets_counter(self):
        history_calls = {'n': 0}

        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'video-bytes')
            if request.url.path.startswith('/history/'):
                history_calls['n'] += 1
                n = history_calls['n']
                if n <= MAX_CONSECUTIVE_ERRORS - 1:
                    raise httpx.ConnectError('blip')
                if n == MAX_CONSECUTIVE_ERRORS:
                    return httpx.Response(200, json={
                        'pid-1': {'status': {'completed': False}, 'outputs': {}}})
                if n == MAX_CONSECUTIVE_ERRORS + 1:
                    raise httpx.ConnectError('blip2')
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'108': {'images': [{
                                  'filename': 'Wan2.2_i2v_0001_.mp4',
                                  'subfolder': 'video', 'type': 'temp'}]}}}})
            return httpx.Response(404)

        res = _run_with_http(_server_req(), handler)
        assert res.data == b'video-bytes'
        assert res.ext == 'mp4'


class TestComfyUIBackendCancelHook:
    def _view_handler(self, seen):
        def handler(request: httpx.Request):
            seen.append(request.url.path)
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'108': {'images': [{
                                  'filename': 'Wan2.2_i2v_0001_.mp4',
                                  'subfolder': 'video', 'type': 'temp'}]}}}})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'video-bytes')
            return httpx.Response(404)
        return handler

    def test_run_with_mock_pool_does_not_self_cancel(self):
        seen = []
        req = _server_req(pool=MagicMock(), instance_name='instX')
        res = _run_with_http(req, self._view_handler(seen))
        assert res.data == b'video-bytes'
        assert res.ext == 'mp4'

    def test_run_with_terminated_pool_cancels_before_submit(self):
        seen = []
        pool = SimpleNamespace(has_terminate_tools_requested=lambda name: True)
        with pytest.raises(MediaGenCancelled):
            _run_with_http(_server_req(pool=pool, instance_name='instX'),
                           self._view_handler(seen))
        assert seen == []

    def test_run_with_stopped_pool_cancels_before_submit(self):
        seen = []
        with pytest.raises(MediaGenCancelled):
            _run_with_http(_server_req(pool=SimpleNamespace(stopped=True)),
                           self._view_handler(seen))
        assert seen == []

    def test_run_stopped_pool_raises_cancelled_end_to_end(self):
        req = _server_req(workflow={'108': {'class_type': 'SaveVideo',
                                            'inputs': {'filename_prefix': 'x'}}},
                          pool=SimpleNamespace(stopped=True))
        with pytest.raises(MediaGenCancelled):
            ComfyUIBackend().run(req)  # pre-submit gate: no client, no HTTP


class TestPreSubmitCancel:
    def test_run_pre_submit_cancel_raises_before_submit(self):
        seen = []

        def handler(request: httpx.Request):
            seen.append(request.url.path)
            return httpx.Response(200, json={'prompt_id': 'p'})

        pool = SimpleNamespace(has_terminate_tools_requested=lambda name: True)
        with pytest.raises(MediaGenCancelled):
            _run_with_http(_server_req(workflow={'108': {'class_type': 'SaveVideo',
                                                         'inputs': {'filename_prefix': 'x'}}},
                                       pool=pool, instance_name='instX'), handler)
        assert seen == []


# ── /view fetch from history outputs (the fix; no disk pre-creation) ─────────

class TestVideoViewFetch:
    def _handler(self, key, content):
        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'108': {key: [{
                                  'filename': 'Wan2.2_i2v_0001_.mp4',
                                  'subfolder': 'video', 'type': 'temp'}]}}}})
            if request.url.path == '/view':
                return httpx.Response(200, content=content)
            return httpx.Response(404)
        return handler

    def test_view_fetch_from_history_images(self):
        captured = []

        def handler(request: httpx.Request):
            captured.append(request)
            return self._handler('images', b'video-bytes')(request)

        res = _run_with_http(_server_req(), handler)
        assert res.data == b'video-bytes'
        assert res.ext == 'mp4'
        views = [r for r in captured if r.url.path == '/view']
        assert len(views) == 1
        assert views[0].url.params['filename'] == 'Wan2.2_i2v_0001_.mp4'
        assert views[0].url.params['subfolder'] == 'video'
        assert views[0].url.params['type'] == 'temp'

    def test_view_fetch_from_history_gifs(self):
        captured = []

        def handler(request: httpx.Request):
            captured.append(request)
            return self._handler('gifs', b'gif-bytes')(request)

        res = _run_with_http(_server_req(), handler)
        assert res.data == b'gif-bytes'
        assert res.ext == 'mp4'
        views = [r for r in captured if r.url.path == '/view']
        assert len(views) == 1
        assert views[0].url.params['filename'] == 'Wan2.2_i2v_0001_.mp4'

    def test_view_fallback_disk_when_history_empty(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.mp4').write_bytes(b'disk-video')
        res = _run_with_http(_server_req(output_dir=str(tmp_path)), _completed_empty)
        assert res.data == b'disk-video'
        assert res.ext == 'mp4'


# ── preflight: video injection + output contract ─────────────────────────────

class TestVideoPreflight:
    def test_preflight_records_output_contract(self, tmp_path):
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_WAN_WF)))
        with patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'):
            ComfyUIBackend().preflight(req)
        assert req.prepared['fetch'] == 'server_file'
        assert req.prepared['output_dir'] == r'C:\comfyui_out'
        assert req.prepared['filename_prefix'] == 'video/Wan2.2_i2v'
        # Real injection: the positive prompt node now carries the request prompt.
        assert req.prepared['workflow']['129_93']['inputs']['text'] == req.prompt

    def test_preflight_requires_output_dir(self, tmp_path):
        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_WAN_WF)),
                                output_dir='')
        with patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'):
            with pytest.raises(RuntimeError) as e:
                ComfyUIBackend().preflight(req)
        assert 'No comfyui.output_dir configured' in str(e.value)

    def test_reference_file_wires_loadimage(self, tmp_path):
        first = tmp_path / 'first.png'
        first.write_bytes(b'png')

        def handler(request: httpx.Request):
            if request.url.path == '/upload/image':
                return httpx.Response(200, json={'name': 'uploaded_first_frame'})
            return httpx.Response(404)

        req, _ = _preflight_req(tmp_path, json.loads(json.dumps(_WAN_WF)))
        req.reference_file = str(first)
        with patch('agent_cascade.tools.media_backends.comfyui.resolve_tool_path',
                   return_value=first), \
             patch('agent_cascade.tools.media_backends.comfyui.httpx.Client',
                   _client_factory(handler)), \
             patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'):
            ComfyUIBackend().preflight(req)
        assert req.prepared['workflow']['97']['inputs']['image'] == 'uploaded_first_frame'


# ── VRAM slotting for the video path ─────────────────────────────────────────

class TestVideoVRAM:
    def test_order_save_unload_run_restore(self, tmp_path):
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        tool.agent_pool.get_instance.return_value = inst
        order = []
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.mp4').write_bytes(b'vid')
        workflow_path = _write_workflow(tmp_path, json.loads(json.dumps(_WAN_WF)))
        cfg = _video_cfg()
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

        with patch('agent_cascade.tools.media_gen._get_media_gen_config', return_value=cfg), \
             patch('agent_cascade.tools.media_backends.comfyui.httpx.Client',
                   _client_factory(handler)), \
             patch('agent_cascade.tools.media_backends.comfyui.time.sleep'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.ensure_ready'), \
             patch('agent_cascade.tools.media_gen.save_media_to_media',
                   return_value='/tmp/media/v.mp4'), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
             patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
             patch('agent_cascade.state_ops.restore_held_slot_state',
                   side_effect=lambda *a, **k: order.append('restore')):
            result = tool.call(
                {'prompt': 'orbit the face', 'backend': 'comfyui',
                 'config': str(workflow_path)},
                agent_instance_name='test-model')

        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].video == '/tmp/media/v.mp4'
        assert 'backend=comfyui' in result[1].text


# ── LIVE WAN integration (deferred; gated) ───────────────────────────────────

@pytest.mark.skipif(os.environ.get('AGENT_CASCADE_RUN_LOCAL_TESTS') != '1',
                    reason='Live WAN i2v run requires a real ComfyUI GPU server')
def test_live_wan_integration():
    """Opt-in real run. Skipped unless AGENT_CASCADE_RUN_LOCAL_TESTS=1."""
    req = _req(config_name=r'C:\workflows\video_wan2_2_14B_i2v.json',
               backend_id='comfyui')
    backend = resolve_backend(req)
    backend.preflight(req)
    res = backend.run(req)
    assert res.data and res.ext in ('mp4', 'webm', 'mkv')
