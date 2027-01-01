"""Tests for the optional ``input_image`` parameter of the image_gen tool.

Covers:
  * Upload wiring — multipart upload, server-returned name/subfolder,
    and failure modes (non-200, missing name, connection error).
  * Wiring into the text-prompt path — exactly-one-LoadImage contract,
    upload BEFORE the VRAM block, clean errors, no orphan upload.
  * SVG guard — ``input_image`` rejected for local SVG rendering.
  * Backward compatibility — absent ``input_image`` yields a byte-identical
    POST /prompt payload (the LoadImage node is never touched).

All external I/O is mocked via ``httpx.MockTransport``. No network, no real
ComfyUI, no cairosvg.
"""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from agent_cascade.tools.image_gen import ImageGen

SERVER = 'http://comfyui:8188'
PROMPT_ID = 'test-prompt-id-001'
FAKE_IMAGE_BYTES = b'\x89PNG\r\n\x1a\n' + b'fake image data'


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _wf_with_loadimage(load_count=1):
    """A zimg-style workflow with a positive CLIPTextEncode and ``load_count`` LoadImage nodes.

    Node id ``'9'`` (and ``'10'``, ...) are the LoadImage nodes with scalar string
    ``image`` inputs — the shape the feature is allowed to wire.
    """
    wf = {
        '6': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'positive'}},
        '7': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}},
        '8': {'class_type': 'KSampler', 'inputs': {'width': 1024, 'height': 1024, 'seed': 1}},
    }
    for i in range(load_count):
        wf[str(9 + i)] = {'class_type': 'LoadImage', 'inputs': {'image': f'ref_{i}.png'}}
    return wf


def _write_wf(tmp_path, load_count=1) -> str:
    p = tmp_path / 'wf.json'
    p.write_text(json.dumps(_wf_with_loadimage(load_count)), encoding='utf-8')
    return str(p)


def _cfg(wf_path: str) -> dict:
    return {'url': SERVER, 'timeout': 60, 'default_workflow': wf_path}


def _error_text(result) -> str | None:
    """Return the error string if ``result`` is the single-item ERROR shape, else None.

    On success the tool returns ``[ContentItem(image=...), ContentItem(text=...)]`` so
    ``result[0].text`` is None — this helper distinguishes the two shapes cleanly.
    """
    if len(result) == 1 and result[0].text and result[0].text.startswith('ERROR'):
        return result[0].text
    return None


def _make_full_transport(prompts, uploaded=None, upload_payload=None,
                         upload_status=200, upload_exc=None) -> httpx.MockTransport:
    """MockTransport serving /upload/image, /prompt, /history and /view.

    ``prompts`` collects every POST /prompt body (for byte-identity / wiring
    checks); ``uploaded`` collects raw POST /upload/image requests.
    """
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == 'POST' and request.url.path == '/upload/image':
            if uploaded is not None:
                uploaded.append(request)
            if upload_exc is not None:
                raise upload_exc
            return httpx.Response(
                upload_status,
                json=upload_payload or {'name': 'cat.png', 'subfolder': '', 'type': 'input'},
            )
        if request.method == 'POST' and request.url.path == '/prompt':
            prompts.append(json.loads(request.content))
            return httpx.Response(200, json={'prompt_id': PROMPT_ID})
        if request.method == 'GET' and request.url.path.startswith('/history/'):
            return httpx.Response(200, json={
                PROMPT_ID: {
                    'status': {'status_str': 'success', 'completed': True},
                    'outputs': {
                        '3': {'images': [{'filename': 'out.png', 'subfolder': '', 'type': 'output'}]},
                    },
                }
            })
        if request.method == 'GET' and request.url.path == '/view':
            return httpx.Response(200, content=FAKE_IMAGE_BYTES)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


class _StubPool:
    """Minimal agent_pool seam exercising the real ImageGen._get_instance wiring."""

    def __init__(self, instance=None, terminate=False):
        self._instance = instance
        self._terminate = terminate
        self.stopped = False

    def get_instance(self, name):
        return self._instance

    def has_terminate_tools_requested(self, name):
        return self._terminate


def _run(tmp_path, params, load_count=1, upload_payload=None, upload_status=200,
         upload_exc=None, resolve_path=None, resolve_exc=None, wf=None, **call_kwargs):
    """Drive ``ImageGen.call()`` end-to-end with a mocked HTTP transport.

    The config store, HTTP transport, media-save pipeline and path resolver
    are boundaries; everything between them (workflow load/inject, upload,
    LoadImage wiring, generation, VRAM gating) runs for real.

    Returns ``(result, prompts, uploaded)`` — captured POST /prompt bodies
    and POST /upload/image requests.
    """
    if wf is not None:
        wf_path = tmp_path / 'wf.json'
        wf_path.write_text(json.dumps(wf), encoding='utf-8')
        wf_path = str(wf_path)
    else:
        wf_path = _write_wf(tmp_path, load_count)
    prompts, uploaded = [], []
    transport = _make_full_transport(prompts, uploaded, upload_payload,
                                     upload_status, upload_exc)
    real_client_cls = httpx.Client
    resolve_kwargs = {}
    if resolve_path is not None:
        resolve_kwargs['return_value'] = resolve_path
    if resolve_exc is not None:
        resolve_kwargs['side_effect'] = resolve_exc
    with patch('agent_cascade.tools.image_gen._get_image_gen_config', return_value=_cfg(wf_path)), \
         patch('agent_cascade.tools.image_gen.httpx.Client',
               side_effect=lambda *a, **k: real_client_cls(transport=transport)), \
         patch('agent_cascade.tools.image_gen.save_image_to_media',
               return_value='/tmp/media/out.png'), \
         patch('time.sleep'), \
         patch('agent_cascade.utils.tool_path_resolver.resolve_tool_path', **resolve_kwargs):
        tool = ImageGen(agent_pool=call_kwargs.pop('agent_pool', None))
        result = tool.call(params, **call_kwargs)
    return result, prompts, uploaded


# ---------------------------------------------------------------------------
# 1. Upload wiring via tool.call
# ---------------------------------------------------------------------------


class TestUploadImage:

    def _call(self, tmp_path, **kwargs):
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        return _run(tmp_path, {'prompt': 'a cat', 'seed': 42, 'input_image': str(img)},
                    resolve_path=img, **kwargs)

    def test_returns_server_name(self, tmp_path):
        result, prompts, _ = self._call(
            tmp_path, upload_payload={'name': 'cat.png', 'subfolder': '', 'type': 'input'})
        assert _error_text(result) is None
        assert prompts[0]['prompt']['9']['inputs']['image'] == 'cat.png'

    def test_subfolder_prefix(self, tmp_path):
        result, prompts, _ = self._call(
            tmp_path, upload_payload={'name': 'cat.png', 'subfolder': 'refs', 'type': 'input'})
        assert _error_text(result) is None
        assert prompts[0]['prompt']['9']['inputs']['image'] == 'refs/cat.png'

    def test_non200_raises(self, tmp_path):
        result, prompts, _ = self._call(tmp_path, upload_status=500)
        assert 'upload failed' in _error_text(result)
        assert len(prompts) == 0

    def test_missing_name_raises(self, tmp_path):
        result, prompts, _ = self._call(
            tmp_path, upload_payload={'subfolder': '', 'type': 'input'})
        assert "missing 'name'" in _error_text(result)
        assert len(prompts) == 0

    def test_connection_error_raises(self, tmp_path):
        result, prompts, _ = self._call(
            tmp_path, upload_exc=httpx.ConnectError('connection refused'))
        assert 'upload failed at' in _error_text(result)
        assert len(prompts) == 0

    def test_sends_multipart_file_not_raw_string(self, tmp_path):
        """The upload must be a real multipart file part, not a raw string form field."""
        img = tmp_path / 'cat.png'
        img.write_bytes(b'MYIMAGEBYTES')
        result, prompts, uploaded = _run(
            tmp_path, {'prompt': 'a cat', 'seed': 42, 'input_image': str(img)},
            resolve_path=img)
        assert _error_text(result) is None
        assert len(uploaded) == 1
        req = uploaded[0]
        assert req.headers['content-type'].startswith('multipart/form-data')
        assert 'application/x-www-form-urlencoded' not in req.headers['content-type']
        body = req.content
        assert b'name="image"' in body      # multipart field name
        assert b'cat.png' in body           # filename part
        assert b'MYIMAGEBYTES' in body      # file content

    @pytest.mark.blackbox_exempt(
        "JWB: _upload_image OSError 'failed to read' branch is unreachable for "
        'directory/missing witnesses via ImageGen.call() — the is_file() guard '
        'rejects them first; only a permission-denied existing file could reach '
        'open() -> OSError, which is not constructible portably in CI; only a '
        'direct _upload_image call reaches it')
    def test_read_error_raises(self, tmp_path):
        """A path that can't be opened for reading (a directory) raises IsADirectoryError
        (an OSError) → clean RuntimeError, not an unhandled exception."""
        from agent_cascade.tools.image_gen import _upload_image
        d = tmp_path / 'adir'
        d.mkdir()
        transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json={'name': 'cat.png', 'subfolder': '', 'type': 'input'})
        )
        with pytest.raises(RuntimeError) as exc_info:
            _upload_image(SERVER, d, client=httpx.Client(transport=transport))
        assert 'failed to read' in str(exc_info.value)


# ---------------------------------------------------------------------------
# 2. Wiring into the text-prompt path (integration via tool.call)
# ---------------------------------------------------------------------------


class TestInputImageWiring:

    def _call_with_input(self, tmp_path, input_image, **kwargs):
        return _run(tmp_path, {'prompt': 'a cat', 'seed': 42, 'input_image': input_image}, **kwargs)

    def test_success_wires_loadimage_to_server_name(self, tmp_path):
        """Upload succeeds → the single LoadImage node is wired to the server name."""
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        result, prompts, uploaded = self._call_with_input(
            tmp_path, str(img), upload_payload={'name': 'cat.png', 'subfolder': '', 'type': 'input'},
            resolve_path=img)
        assert _error_text(result) is None
        assert result[0].image == '/tmp/media/out.png'
        assert len(uploaded) == 1
        assert prompts[0]['prompt']['9']['inputs']['image'] == 'cat.png'

    def test_subfolder_handling(self, tmp_path):
        """Non-empty subfolder → graph value is 'subfolder/name'."""
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        result, prompts, _ = self._call_with_input(
            tmp_path, str(img),
            upload_payload={'name': 'cat.png', 'subfolder': 'refs', 'type': 'input'},
            resolve_path=img)
        assert _error_text(result) is None
        assert prompts[0]['prompt']['9']['inputs']['image'] == 'refs/cat.png'

    def test_duplicate_rename_uses_server_name(self, tmp_path):
        """ComfyUI renames a duplicate → the tool uses the returned name, not the local filename."""
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        result, prompts, _ = self._call_with_input(
            tmp_path, str(img),
            upload_payload={'name': 'cat (1).png', 'subfolder': '', 'type': 'input'},
            resolve_path=img)
        assert _error_text(result) is None
        wired = prompts[0]['prompt']['9']['inputs']['image']
        assert wired == 'cat (1).png'
        assert wired != 'cat.png'  # not the local filename

    def test_multiple_loadimage_nodes_errors_no_upload(self, tmp_path):
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        result, prompts, uploaded = self._call_with_input(
            tmp_path, str(img), load_count=2,
            upload_payload={'name': 'cat.png', 'subfolder': '', 'type': 'input'},
            resolve_path=img)
        assert 'ERROR' in result[0].text
        assert 'exactly one' in result[0].text
        assert '2' in result[0].text
        assert len(uploaded) == 0          # no orphan upload
        assert len(prompts) == 0

    def test_no_loadimage_node_errors_no_upload(self, tmp_path):
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        result, prompts, uploaded = self._call_with_input(
            tmp_path, str(img), load_count=0,
            upload_payload={'name': 'cat.png', 'subfolder': '', 'type': 'input'},
            resolve_path=img)
        assert 'ERROR' in result[0].text
        assert 'LoadImage' in result[0].text
        assert len(uploaded) == 0
        assert len(prompts) == 0

    def test_missing_file_errors_before_upload(self, tmp_path):
        missing = tmp_path / 'nope.png'   # does not exist
        result, prompts, uploaded = self._call_with_input(
            tmp_path, str(missing),
            upload_payload={'name': 'cat.png', 'subfolder': '', 'type': 'input'},
            resolve_path=missing,         # resolver returns a path that is not a file
        )
        assert 'ERROR' in result[0].text
        assert 'not found' in result[0].text
        assert len(uploaded) == 0
        assert len(prompts) == 0

    def test_path_outside_allowed_dirs_errors(self, tmp_path):
        """resolve_tool_path ValueError → clean ERROR, no upload."""
        result, prompts, uploaded = self._call_with_input(
            tmp_path, '/outside/allowed/cat.png',
            upload_payload={'name': 'cat.png', 'subfolder': '', 'type': 'input'},
            resolve_exc=ValueError("Path '/outside/allowed/cat.png' is outside the allowed RO directories"),
        )
        assert 'ERROR' in result[0].text
        assert 'Invalid input_image path' in result[0].text
        assert len(uploaded) == 0
        assert len(prompts) == 0

    @pytest.mark.parametrize('bad', [['a.png'], {'path': 'a.png'}, True, 42])
    def test_non_string_input_image_errors(self, tmp_path, bad):
        """Non-string input_image → schema validation rejects before generation.

        ``call()`` validates against the tool schema first; a non-string
        ``input_image`` raises ``ValidationError`` before any config read,
        upload, or POST /prompt (the text-prompt guard's ERROR return is
        only reachable when validation passes, e.g. whitespace strings).
        """
        from jsonschema.exceptions import ValidationError
        with pytest.raises(ValidationError):
            _run(tmp_path, {'prompt': 'a cat', 'seed': 42, 'input_image': bad})

    @pytest.mark.parametrize('ws', ['   ', '\t'])
    def test_whitespace_only_input_image_errors(self, tmp_path, ws):
        """Whitespace-only input_image → the ``.strip()`` guard returns a clean ERROR.

        Empty string ('') is falsy and skips the entire block (same as absent),
        so it is NOT an error — only non-empty whitespace triggers the guard.
        """
        result, prompts, uploaded = self._call_with_input(tmp_path, ws)
        assert len(result) == 1
        assert 'ERROR' in result[0].text
        assert 'non-empty string' in result[0].text
        assert len(prompts) == 0
        assert len(uploaded) == 0

    def test_empty_string_input_image_is_noop(self, tmp_path):
        """Empty-string input_image is falsy → skips the block entirely (same as absent)."""
        result, prompts, _ = self._call_with_input(tmp_path, '')
        assert _error_text(result) is None
        assert len(prompts) == 1
        assert prompts[0]['prompt']['9']['inputs']['image'] == 'ref_0.png'

    @pytest.mark.parametrize('mode', ['non200', 'missing_name', 'conn_error'])
    def test_upload_failure_clean_error_no_vram_save(self, tmp_path, mode):
        """Upload failure → clean ERROR and NO VRAM save (upload precedes the VRAM block)."""
        if mode == 'non200':
            payload, status, exc = {'name': 'cat.png'}, 500, None
        elif mode == 'missing_name':
            payload, status, exc = {'subfolder': '', 'type': 'input'}, 200, None
        else:
            payload, status, exc = None, 200, httpx.ConnectError('connection refused')

        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        mock_instance = MagicMock()
        mock_instance._last_endpoint_config = {
            'state_save_enabled': True,
            'api_base': 'http://localhost:1234',
            'model': 'test-model',
        }
        wf_path = _write_wf(tmp_path, 1)
        prompts, uploaded = [], []
        transport = _make_full_transport(prompts, uploaded, payload, status, exc)
        real_client_cls = httpx.Client
        with patch('agent_cascade.tools.image_gen._get_image_gen_config', return_value=_cfg(wf_path)), \
             patch('agent_cascade.tools.image_gen.httpx.Client',
                   side_effect=lambda *a, **k: real_client_cls(transport=transport)), \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/out.png'), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', return_value=True) as mock_save, \
             patch('agent_cascade.utils.tool_path_resolver.resolve_tool_path', return_value=img):
            tool = ImageGen(agent_pool=_StubPool(instance=mock_instance))
            result = tool.call({'prompt': 'a cat', 'seed': 42, 'input_image': str(img)},
                               agent_instance_name='test-model')

        assert len(result) == 1
        assert 'ERROR' in result[0].text
        assert len(prompts) == 0
        mock_save.assert_not_called()  # returned before the VRAM block

    def test_svg_with_input_image_errors(self):
        """SVG prompt + input_image → clean ERROR (input_image is ComfyUI-only)."""
        tool = ImageGen()
        svg = '<svg width="10" height="10"><rect/></svg>'
        result = tool.call({'prompt': svg, 'input_image': '/tmp/cat.png'})
        assert len(result) == 1
        assert 'ERROR' in result[0].text
        assert 'SVG' in result[0].text

    def test_graph_ref_loadimage_ignored(self, tmp_path):
        """A LoadImage node with a graph-ref image input (['id', 0]) is NOT wireable and is
        ignored; only the scalar-string LoadImage node is wired (the v1 contract)."""
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        wf = _wf_with_loadimage(1)  # node '9' = scalar-string LoadImage
        wf['20'] = {'class_type': 'LoadImage', 'inputs': {'image': ['15', 0]}}  # graph ref
        result, prompts, _ = _run(
            tmp_path, {'prompt': 'a cat', 'seed': 42, 'input_image': str(img)},
            wf=wf, resolve_path=img)

        assert _error_text(result) is None
        assert prompts[0]['prompt']['9']['inputs']['image'] == 'cat.png'    # scalar node wired
        assert prompts[0]['prompt']['20']['inputs']['image'] == ['15', 0]   # graph-ref node untouched

    def test_only_graph_ref_loadimage_errors(self, tmp_path):
        """If the only LoadImage node uses a graph-ref image input, it's not wireable → clean
        'no standard LoadImage node' error, no upload."""
        img = tmp_path / 'cat.png'
        img.write_bytes(b'x')
        wf = _wf_with_loadimage(0)  # no scalar-string LoadImage
        wf['20'] = {'class_type': 'LoadImage', 'inputs': {'image': ['15', 0]}}
        result, prompts, uploaded = _run(
            tmp_path, {'prompt': 'a cat', 'seed': 42, 'input_image': str(img)},
            wf=wf, resolve_path=img)

        assert 'ERROR' in result[0].text
        assert 'LoadImage' in result[0].text
        assert len(uploaded) == 0  # no orphan upload
        assert len(prompts) == 0


# ---------------------------------------------------------------------------
# 3. Backward compatibility — absent param = byte-identical
# ---------------------------------------------------------------------------


class TestBackwardCompat:

    def test_absent_param_is_byte_identical(self, tmp_path):
        """Without input_image the POST /prompt payload is byte-identical across runs and
        the LoadImage node is never touched; with it, the payload differs (discriminates)."""
        wf_path = _write_wf(tmp_path, 1)
        img = tmp_path / 'cat.png'
        img.write_bytes(b'PNGDATA')

        def run(params):
            prompts = []
            transport = _make_full_transport(prompts)
            # Capture the REAL client class BEFORE patching (image_gen.httpx IS the httpx
            # module, so patching image_gen.httpx.Client replaces httpx.Client itself).
            real_client_cls = httpx.Client
            # side_effect (not return_value): the present-param run calls httpx.Client()
            # twice — once in _upload_image (which closes it) and once in _comfyui_generate —
            # so each call must get a FRESH client sharing the same transport.
            with patch('agent_cascade.tools.image_gen._get_image_gen_config', return_value=_cfg(wf_path)), \
                 patch('agent_cascade.tools.image_gen.httpx.Client',
                       side_effect=lambda *a, **k: real_client_cls(transport=transport)), \
                 patch('agent_cascade.tools.image_gen.save_image_to_media',
                       return_value='/tmp/media/out.png'), \
                 patch('time.sleep'), \
                 patch('agent_cascade.utils.tool_path_resolver.resolve_tool_path', return_value=img):
                tool = ImageGen()
                result = tool.call(params)
            return result, prompts

        # Two absent-param runs → byte-identical payload.
        res_a, p_a = run({'prompt': 'a cat', 'seed': 42})
        res_b, p_b = run({'prompt': 'a cat', 'seed': 42})
        assert _error_text(res_a) is None
        assert _error_text(res_b) is None
        assert len(p_a) == 1 and len(p_b) == 1
        assert json.dumps(p_a[0], sort_keys=True) == json.dumps(p_b[0], sort_keys=True)
        # The LoadImage node is untouched when input_image is absent.
        assert p_a[0]['prompt']['9']['inputs']['image'] == 'ref_0.png'

        # Present-param run → payload DIFFERS (LoadImage wired) — proves the test discriminates.
        res_c, p_c = run({'prompt': 'a cat', 'seed': 42, 'input_image': str(img)})
        assert _error_text(res_c) is None
        assert p_c[0]['prompt']['9']['inputs']['image'] == 'cat.png'
        assert json.dumps(p_c[0], sort_keys=True) != json.dumps(p_a[0], sort_keys=True)
