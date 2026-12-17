"""Tests for the ComfyUI VIDEO path (media_gen increment 2, build step 5).

Covers the video-specific logic WITHOUT a live GPU run:
  * preflight reuses the IMAGE injection (the WAN i2v workflow has CLIPTextEncode
    nodes + direct-int width/height on WanImageToVideo, so ``_inject_params``
    works unchanged) and records the disk-save output contract (output_dir from
    CONFIG, save-node filename_prefix).
  * reference_file → LoadImage first-frame wiring (i2v).
  * output extraction: the newest matching file under ``output_dir/<subfolder>``
    matching the save-node prefix, extension detected at runtime.
  * full submit→poll→extract path with a mocked httpx transport + tmp files.
  * VRAM slotting (preflight before VRAM; restore on error).

The LIVE WAN integration run is gated on AGENT_CASCADE_RUN_LOCAL_TESTS=1 and is
otherwise SKIPPED — a real generation is a separate verification, not part of the
mocked unit suite.
"""

import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import httpx

from agent_cascade.tools.media_gen import (
    MediaGen,
    _invalidate_media_gen_config,
)
from agent_cascade.tools.media_backends import resolve_backend
from agent_cascade.tools.media_backends.base import MediaRequest, MediaGenCancelled
from agent_cascade.tools.media_backends.comfyui import ComfyUIBackend
from agent_cascade.tools.media_backends.comfyui import (
    MAX_CONSECUTIVE_ERRORS,
    _find_newest_output,
    _find_save_node_prefix,
    _split_prefix,
    _comfyui_generate_to_file,
)


@pytest.fixture(autouse=True)
def _bust_config_cache():
    _invalidate_media_gen_config()
    yield
    _invalidate_media_gen_config()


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


# ── extraction logic (pure, tmp files) ───────────────────────────────────────

class TestVideoExtraction:
    def test_split_prefix(self):
        assert _split_prefix('video/Wan2.2_i2v') == ('video', 'Wan2.2_i2v')
        assert _split_prefix('audio/YuE2') == ('audio', 'YuE2')
        assert _split_prefix('plain') == ('', 'plain')

    def test_find_save_node_prefix(self):
        assert _find_save_node_prefix(_WAN_WF) == 'video/Wan2.2_i2v'

    def test_find_save_node_prefix_vhs(self):
        # VideoHelperSuite graphs carry the prefix on VHS_VideoCombine.
        wf = {'145': {'inputs': {'filename_prefix': 'luckyw/Video/2026-12-14/x',
                                 'format': 'video/h265-mp4'},
                      'class_type': 'VHS_VideoCombine'}}
        assert _find_save_node_prefix(wf) == 'luckyw/Video/2026-12-14/x'

    def test_find_newest_output_picks_new_file(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        old = out / 'Wan2.2_i2v_0001_.mp4'
        old.write_bytes(b'old')
        new = out / 'Wan2.2_i2v_0002_.mp4'
        new.write_bytes(b'new-video-bytes')
        # 'old' existed before the run; 'new' is the fresh output.
        found = _find_newest_output(str(tmp_path), 'video/Wan2.2_i2v',
                                   submit_time=0.0, preexisting={old.name})
        assert found is not None
        data, ext = found
        assert data == b'new-video-bytes'
        assert ext == 'mp4'  # detected at runtime, never assumed

    def test_find_newest_output_runtime_ext(self, tmp_path):
        # A different extension is detected, not hardcoded.
        out = tmp_path / 'video'
        out.mkdir()
        f = out / 'Wan2.2_i2v_0001_.webm'
        f.write_bytes(b'webm-bytes')
        found = _find_newest_output(str(tmp_path), 'video/Wan2.2_i2v',
                                   submit_time=0.0, preexisting=set())
        assert found == (b'webm-bytes', 'webm')

    def test_find_newest_output_none_when_dir_missing(self, tmp_path):
        assert _find_newest_output(str(tmp_path / 'nope'), 'video/X',
                                  submit_time=0.0, preexisting=set()) is None

    def test_find_newest_output_none_when_no_match(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'other.mp4').write_bytes(b'x')
        assert _find_newest_output(str(tmp_path), 'video/Wan2.2_i2v',
                                  submit_time=0.0, preexisting=set()) is None


# ── full submit→poll→extract with mocked httpx ───────────────────────────────

class TestVideoGenerateToFile:
    def test_generate_to_file_reads_written_file(self, tmp_path):
        out = tmp_path / 'video'
        out.mkdir()
        produced = out / 'Wan2.2_i2v_0001_.mp4'
        produced.write_bytes(b'generated-video')

        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True}, 'outputs': {}}})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        data, ext, meta = _comfyui_generate_to_file(
            'http://127.0.0.1:8188', _WAN_WF, str(tmp_path), timeout=10,
            client=client,
        )
        assert data == b'generated-video'
        assert ext == 'mp4'

    def test_generate_to_file_no_output_raises(self, tmp_path):
        # Completed but no file written → clear error.
        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True}, 'outputs': {}}})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(RuntimeError) as e:
            _comfyui_generate_to_file(
                'http://127.0.0.1:8188', _WAN_WF, str(tmp_path / 'empty'),
                timeout=10, client=client)
        assert 'no output file was found' in str(e.value)

    def test_generate_to_file_no_save_node_raises(self):
        wf = {'1': {'inputs': {}, 'class_type': 'KSampler'}}
        with pytest.raises(RuntimeError) as e:
            _comfyui_generate_to_file('http://x', wf, '/tmp', timeout=10,
                                      client=httpx.Client())
        assert 'No video/audio save node' in str(e.value)


# ── BUG_0625: cooperative cancel + dead-server fail-fast in the poll loop ─────

class TestVideoCancelAndDeadServerFastFail:
    """The poll loop now (a) honours a cancel_check hook (the calling instance's
    tool-terminate signal) and (b) fails fast after MAX_CONSECUTIVE_ERRORS
    consecutive unreachable /history polls instead of silently spinning to the
    hard timeout. time.sleep is patched everywhere so nothing actually waits."""

    def test_generate_to_file_cancel_check_breaks_loop(self):
        # cancel_check() returning True aborts on the FIRST iteration and raises
        # MediaGenCancelled (not the 900s TimeoutError the old code would hit).
        def handler(request: httpx.Request):
            # Only the submit POST is ever reached — the loop raises before the
            # first /history poll.
            return httpx.Response(200, json={'prompt_id': 'pid-1'})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        calls = {'n': 0}

        def cancel():
            calls['n'] += 1
            return True

        with patch('agent_cascade.tools.media_backends.comfyui.time.sleep'):
            with pytest.raises(MediaGenCancelled):
                _comfyui_generate_to_file(
                    'http://x', _WAN_WF, r'C:\does\not\exist', timeout=900,
                    client=client, cancel_check=cancel,
                )
        assert calls['n'] == 1  # cancelled on iteration 1, not after ~450 polls

    def test_generate_to_file_dead_server_fails_fast(self):
        # The submit succeeds, then EVERY /history poll is a connection failure.
        # After exactly MAX_CONSECUTIVE_ERRORS of them the loop raises a RuntimeError
        # naming the server-gone condition — it does NOT keep polling to the timeout.
        attempts = {'n': 0}

        def dead(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            attempts['n'] += 1
            raise httpx.ConnectError('connection refused')  # RequestError subclass

        client = httpx.Client(transport=httpx.MockTransport(dead))
        with patch('agent_cascade.tools.media_backends.comfyui.time.sleep'):
            with pytest.raises(RuntimeError) as e:
                _comfyui_generate_to_file(
                    'http://x', _WAN_WF, r'C:\does\not\exist', timeout=900, client=client)
        assert 'became unreachable mid-render' in str(e.value)
        assert 'server likely died' in str(e.value)
        # Exactly the threshold — proves a fail-fast, not a full 900s timeout walk.
        assert attempts['n'] == MAX_CONSECUTIVE_ERRORS

    def test_generate_to_file_transient_error_resets_counter(self):
        # Transient /history failures must NOT accumulate across a reachable poll.
        # Pattern: (N-1) connection failures, then ONE reachable-but-still-running
        # 200 (resets the counter), then ONE more failure, then completion. Without
        # the reset the trailing failure would be the 15th consecutive one and trip
        # the fail-fast RuntimeError; with the reset the render succeeds.
        history_calls = {'n': 0}

        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'video-bytes')
            if request.url.path.startswith('/history/'):
                history_calls['n'] += 1
                n = history_calls['n']
                if n <= MAX_CONSECUTIVE_ERRORS - 1:          # 14 transient failures
                    raise httpx.ConnectError('blip')
                if n == MAX_CONSECUTIVE_ERRORS:              # reachable → RESET the counter
                    return httpx.Response(200, json={
                        'pid-1': {'status': {'completed': False}, 'outputs': {}}})
                if n == MAX_CONSECUTIVE_ERRORS + 1:          # one more failure after reset
                    raise httpx.ConnectError('blip2')
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'108': {'images': [{
                                  'filename': 'Wan2.2_i2v_0001_.mp4',
                                  'subfolder': 'video', 'type': 'temp'}]}}}})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch('agent_cascade.tools.media_backends.comfyui.time.sleep'):
            data, ext, meta = _comfyui_generate_to_file(
                'http://127.0.0.1:8188', _WAN_WF, r'C:\does\not\exist',
                timeout=900, client=client,
            )
        assert data == b'video-bytes'
        assert ext == 'mp4'


class TestComfyUIBackendCancelHook:
    """run() builds a peek-based cancel_check from the request's pool and threads
    it into the video/music poll. The getattr + `is True` guard keeps a MagicMock
    pool inert (auto-fabricated method is never `is True`) while a real pool that
    signals terminate DOES produce a cancel_check that returns True."""

    def _req(self):
        req = MediaRequest(backend_id='comfyui')
        req.prepared = {'fetch': 'server_file', 'url': 'http://x',
                        'workflow': {}, 'output_dir': r'C:\does\not\exist', 'timeout': 10}
        req.agent_instance_name = 'instX'
        return req

    def test_run_with_mock_pool_does_not_self_cancel(self):
        # A MagicMock pool's has_terminate_tools_requested(name) returns a truthy
        # Mock — but `is True` is False, so cancel_check() is False and the render
        # runs normally (no spurious MediaGenCancelled). This is the load-bearing
        # inertness guard against the magicmock-pool-setting-truthy-default trap.
        req = self._req()
        req.agent_pool = MagicMock()
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate_to_file',
                   return_value=(b'x', 'mp4', {})) as m, \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            res = ComfyUIBackend().run(req)
        assert res.ext == 'mp4'  # completed normally, did not raise
        passed = m.call_args.kwargs.get('cancel_check')
        assert passed is not None and passed() is False

    def test_run_with_terminated_pool_cancels(self):
        # A pool that reports terminate (returns a literal True) yields a
        # cancel_check whose () is True — proves the guard is not over-tightened.
        req = self._req()
        req.agent_pool = SimpleNamespace(
            has_terminate_tools_requested=lambda name: True)
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate_to_file',
                   return_value=(b'x', 'mp4', {})) as m, \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            ComfyUIBackend().run(req)
        passed = m.call_args.kwargs.get('cancel_check')
        assert passed is not None and passed() is True

    def test_run_with_stopped_pool_cancels(self):
        # Fix 1 (pool.stopped latch): a pool that reports no terminate signal but is
        # stopped (and carries no instance name) must still yield cancel_check () True.
        req = self._req()
        req.agent_instance_name = None
        req.agent_pool = SimpleNamespace(stopped=True)
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate_to_file',
                   return_value=(b'x', 'mp4', {})) as m, \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            ComfyUIBackend().run(req)
        passed = m.call_args.kwargs.get('cancel_check')
        assert passed is not None and passed() is True

    def test_run_stopped_pool_raises_cancelled_end_to_end(self):
        # Fix 1 + Fix 2 wired end-to-end through the REAL _comfyui_generate_to_file:
        # a stopped pool cancels at the pre-submit gate (before any client/job), so the
        # render raises MediaGenCancelled instead of spinning to the hard timeout.
        req = MediaRequest(backend_id='comfyui')
        req.prepared = {'fetch': 'server_file', 'url': 'http://x',
                        'workflow': {'108': {'class_type': 'SaveVideo',
                                             'inputs': {'filename_prefix': 'x'}}},
                        'output_dir': r'C:\does\not\exist', 'timeout': 10}
        req.agent_instance_name = None
        req.agent_pool = SimpleNamespace(stopped=True)
        with patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            with pytest.raises(MediaGenCancelled):
                ComfyUIBackend().run(req)


class TestPreSubmitCancel:
    """Fix 2: _comfyui_generate_to_file must bail on cancel_check() BEFORE the /prompt
    submit, so a batch terminate/stopped does not orphan GPU jobs for the N-1 items
    that never polled."""

    def test_pre_submit_cancel_raises_before_submit(self):
        attempts = {'n': 0}

        def handler(request: httpx.Request):
            attempts['n'] += 1
            return httpx.Response(200, json={'prompt_id': 'p'})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(MediaGenCancelled):
            _comfyui_generate_to_file(
                'http://127.0.0.1:8188',
                {'108': {'class_type': 'SaveVideo', 'inputs': {'filename_prefix': 'x'}}},
                r'C:\does\not\exist', timeout=10, client=client,
                cancel_check=lambda: True)
        client.close()
        assert attempts['n'] == 0   # zero HTTP: cancelled at the pre-submit gate


# ── /view fetch from history outputs (the fix; no disk pre-creation) ─────────

class TestVideoViewFetch:
    """Regression guard: video is fetched via /view from the history entry.

    These FAIL on the pre-fix code (which only disk-scans ``output_dir``): no file
    is pre-created on disk, so the old code would raise 'no output file was found'.
    """

    def test_view_fetch_from_history_images(self):
        captured = []

        def handler(request: httpx.Request):
            captured.append(request)
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'108': {'images': [
                                  {'filename': 'Wan2.2_i2v_0001_.mp4',
                                   'subfolder': 'video', 'type': 'temp'}]}}}})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'video-bytes')
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        # output_dir points at a non-existent dir: the /view path must be taken,
        # the disk fallback must NOT be reached.
        data, ext, meta = _comfyui_generate_to_file(
            'http://127.0.0.1:8188', _WAN_WF, r'C:\does\not\exist',
            timeout=10, client=client,
        )
        assert data == b'video-bytes'
        assert ext == 'mp4'  # derived from the history filename, not assumed
        views = [r for r in captured if r.url.path == '/view']
        assert len(views) == 1
        assert views[0].url.params['filename'] == 'Wan2.2_i2v_0001_.mp4'
        assert views[0].url.params['subfolder'] == 'video'
        # 'temp' (not the 'output' default) proves the type is read from history.
        assert views[0].url.params['type'] == 'temp'

    def test_view_fetch_from_history_gifs(self):
        # SaveVideo may emit ``gifs`` instead of ``images``; both must be accepted.
        captured = []

        def handler(request: httpx.Request):
            captured.append(request)
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True},
                              'outputs': {'108': {'gifs': [
                                  {'filename': 'Wan2.2_i2v_0001_.mp4',
                                   'subfolder': 'video', 'type': 'output'}]}}}})
            if request.url.path == '/view':
                return httpx.Response(200, content=b'gif-bytes')
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        data, ext, meta = _comfyui_generate_to_file(
            'http://127.0.0.1:8188', _WAN_WF, r'C:\does\not\exist',
            timeout=10, client=client,
        )
        assert data == b'gif-bytes'
        assert ext == 'mp4'
        views = [r for r in captured if r.url.path == '/view']
        assert len(views) == 1
        assert views[0].url.params['filename'] == 'Wan2.2_i2v_0001_.mp4'

    def test_view_fallback_disk_when_history_empty(self, tmp_path):
        # History carries no coordinates → the disk fallback still returns the file.
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.mp4').write_bytes(b'disk-video')

        def handler(request: httpx.Request):
            if request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': 'pid-1'})
            if request.url.path.startswith('/history/'):
                return httpx.Response(200, json={
                    'pid-1': {'status': {'completed': True}, 'outputs': {}}})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        data, ext, meta = _comfyui_generate_to_file(
            'http://127.0.0.1:8188', _WAN_WF, str(tmp_path), timeout=10,
            client=client,
        )
        assert data == b'disk-video'
        assert ext == 'mp4'


# ── preflight: video injection + output contract ─────────────────────────────

class TestVideoPreflight:
    def test_preflight_records_output_contract(self):
        req = _req(config_name=r'C:\workflows\video_wan2_2_14B_i2v.json',
                   backend_id='comfyui', media_type='video')
        with patch('agent_cascade.tools.media_backends.comfyui._load_workflow',
                   return_value=json.loads(json.dumps(_WAN_WF))), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_params',
                   return_value=(_WAN_WF, [])), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_sampler_params',
                   return_value=({}, [])):
            ComfyUIBackend().preflight(req)
        assert req.prepared['fetch'] == 'server_file'
        assert req.prepared['output_dir'] == r'C:\comfyui_out'
        assert req.prepared['filename_prefix'] == 'video/Wan2.2_i2v'

    def test_preflight_requires_output_dir(self):
        req = _req(config_name=r'C:\workflows\video_wan2_2_14B_i2v.json',
                   backend_id='comfyui', media_type='video')
        req.config = {**_video_cfg(), 'comfyui': {**_video_cfg()['comfyui'],
                                                  'output_dir': ''}}
        with patch('agent_cascade.tools.media_backends.comfyui._load_workflow',
                   return_value=json.loads(json.dumps(_WAN_WF))), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_params',
                   return_value=(_WAN_WF, [])), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_sampler_params',
                   return_value=({}, [])):
            with pytest.raises(RuntimeError) as e:
                ComfyUIBackend().preflight(req)
        assert 'No comfyui.output_dir configured' in str(e.value)

    def test_reference_file_wires_loadimage(self):
        req = _req(config_name=r'C:\workflows\video_wan2_2_14B_i2v.json',
                   backend_id='comfyui', media_type='video', reference_file=r'C:\inside\first.png')
        req.agent_pool = MagicMock()
        resolved = MagicMock()
        resolved.is_file.return_value = True
        wf = json.loads(json.dumps(_WAN_WF))
        with patch('agent_cascade.tools.media_backends.comfyui.resolve_tool_path',
                   return_value=resolved), \
             patch('agent_cascade.tools.media_backends.comfyui._load_workflow',
                   return_value=wf), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_params',
                   return_value=(wf, [])), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_sampler_params',
                   return_value=({}, [])), \
             patch('agent_cascade.tools.media_backends.comfyui._upload_image',
                   return_value='uploaded_first_frame'):
            ComfyUIBackend().preflight(req)
        assert req.prepared['workflow']['97']['inputs']['image'] == 'uploaded_first_frame'


# ── VRAM slotting for the video path ─────────────────────────────────────────

class TestVideoVRAM:
    def test_order_save_unload_run_restore(self, tmp_path):
        tool = MediaGen()
        order = []
        out = tmp_path / 'video'
        out.mkdir()
        (out / 'Wan2.2_i2v_0001_.mp4').write_bytes(b'vid')

        def _save(inst):
            order.append('save'); return True

        def _unload(base):
            order.append('unload'); return True

        def _restore(inst, held_endpoint_cfg=None):
            order.append('restore'); return True

        def _gen(url, workflow, output_dir, timeout, client=None, cancel_check=None):
            order.append('run')
            return b'vid', 'mp4', {}

        with patch.object(tool, '_get_instance', return_value=_fake_instance()), \
              patch('agent_cascade.tools.media_gen._get_media_gen_config', return_value=_video_cfg()), \
              patch('agent_cascade.tools.media_backends.comfyui._load_workflow',
                    return_value=json.loads(json.dumps(_WAN_WF))), \
              patch('agent_cascade.tools.media_backends.comfyui._inject_params',
                    return_value=(_WAN_WF, [])), \
              patch('agent_cascade.tools.media_backends.comfyui._inject_sampler_params',
                    return_value=({}, [])), \
              patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate_to_file',
                    side_effect=_gen), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/v.mp4'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
              patch('agent_cascade.state_ops.restore_instance_state', side_effect=_restore):
            result = tool.call({'prompt': 'orbit the face', 'backend': 'comfyui',
                                'config': r'C:\workflows\video_wan2_2_14B_i2v.json'})

        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].video == '/tmp/media/v.mp4'
        assert 'backend=comfyui' in result[1].text


# ── LIVE WAN integration (deferred; gated) ───────────────────────────────────

@pytest.mark.skipif(os.environ.get('AGENT_CASCADE_RUN_LOCAL_TESTS') != '1',
                    reason='Live WAN i2v run requires a real ComfyUI GPU server')
def test_live_wan_integration():
    """Opt-in real run. Skipped unless AGENT_CASCADE_RUN_LOCAL_TESTS=1."""
    cfg = _video_cfg()
    req = _req(config_name=r'C:\workflows\video_wan2_2_14B_i2v.json',
               backend_id='comfyui')
    backend = resolve_backend(req)
    backend.preflight(req)
    res = backend.run(req)
    assert res.data and res.ext in ('mp4', 'webm', 'mkv')
