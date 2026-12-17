"""Unit tests for the image_gen tool (agent_cascade/tools/image_gen.py).

Covers:
  * SVG detection (_is_svg_code)
  * Workflow loading (_load_workflow)
  * Parameter injection (_inject_params) — zimg and flux2 patterns
  * ComfyUI client (_comfyui_generate) via httpx.MockTransport
  * Config access (_get_image_gen_config / _invalidate_image_gen_config)
  * End-to-end return format (SVG path, fully mocked)

All external I/O is mocked. No network calls, no real cairosvg rendering.
"""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from agent_cascade.llm.schema import ContentItem
from agent_cascade.tools.image_gen import (ImageGen, MAX_CONSECUTIVE_ERRORS, _comfyui_generate,
                                           _get_image_gen_config, _inject_params,
                                           _invalidate_image_gen_config, _is_svg_code, _list_workflows, _load_workflow,
                                           _svg_dimensions)
from agent_cascade.tools.media_backends.base import MediaGenCancelled

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _bust_config_cache():
    """Ensure the image_gen config cache is clean before and after every test."""
    _invalidate_image_gen_config()
    yield
    _invalidate_image_gen_config()


@pytest.fixture
def fake_config_path(tmp_path):
    """Point _image_gen_config_path at a file inside tmp_path."""
    cfg_file = tmp_path / 'config' / 'image_gen.json'
    cfg_file.parent.mkdir(parents=True, exist_ok=True)

    with patch('agent_cascade.tools.image_gen._image_gen_config_path', return_value=cfg_file):
        yield cfg_file


# ---------------------------------------------------------------------------
# 1. SVG detection
# ---------------------------------------------------------------------------


class TestIsSvgCode:

    @pytest.mark.parametrize(
        'text,expected',
        [
            ('<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>', True),
            ('<?xml version="1.0" encoding="UTF-8"?><svg><circle r="5"/></svg>', True),
            ('  \n\t<svg width="10"><path d="M0 0"/></svg>', True),
            ('hello world', False),
            ('<svg>', False),
            ('', False),
            (None, False),  # type: ignore[arg-type]
            ('<?xml version="1.0"?><html></html>', False),
            ('<SVG><rect/></SVG>', False),  # uppercase not matched
        ])
    def test_detection(self, text, expected):
        assert _is_svg_code(text) is expected


# ---------------------------------------------------------------------------
# 1b. SVG dimensions extraction
# ---------------------------------------------------------------------------


class TestSvgDimensions:

    def test_extracts_width_height(self):
        svg = '<svg width="800" height="600"><rect/></svg>'
        assert _svg_dimensions(svg) == (800, 600)

    def test_fallback_when_missing(self):
        svg = '<svg><rect/></svg>'
        assert _svg_dimensions(svg) == (1024, 1024)

    def test_custom_fallback(self):
        svg = '<svg><rect/></svg>'
        assert _svg_dimensions(svg, fallback_width=50, fallback_height=75) == (50, 75)

    def test_float_values_truncated_to_int(self):
        svg = '<svg width="100.7" height="200.3"><rect/></svg>'
        assert _svg_dimensions(svg) == (100, 200)

    def test_malformed_svg_never_raises(self):
        # Should return fallback without raising
        assert _svg_dimensions('not an svg at all') == (1024, 1024)


# ---------------------------------------------------------------------------
# 2. Workflow loading
# ---------------------------------------------------------------------------


class TestLoadWorkflow:

    def test_valid_json_returns_dict(self, tmp_path):
        wf = {'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'hi'}}}
        p = tmp_path / 'wf.json'
        p.write_text(json.dumps(wf), encoding='utf-8')
        result = _load_workflow(str(p))
        assert result == wf

    def test_nonexistent_path_raises(self, tmp_path):
        missing = tmp_path / 'nope.json'
        with pytest.raises(FileNotFoundError) as exc_info:
            _load_workflow(str(missing))
        assert str(missing) in str(exc_info.value)

    def test_invalid_json_raises(self, tmp_path):
        p = tmp_path / 'bad.json'
        p.write_text('not json at all {{{', encoding='utf-8')
        with pytest.raises(json.JSONDecodeError):
            _load_workflow(str(p))

    def test_non_dict_json_raises_value_error(self, tmp_path):
        p = tmp_path / 'list.json'
        p.write_text('[1, 2, 3]', encoding='utf-8')
        with pytest.raises(ValueError, match='must be an object'):
            _load_workflow(str(p))


# ---------------------------------------------------------------------------
# 2b. Workflow listing
# ---------------------------------------------------------------------------


class TestListWorkflows:

    def test_missing_dir_returns_empty(self, tmp_path):
        assert _list_workflows(str(tmp_path / 'nonexistent')) == []

    def test_globs_json_files(self, tmp_path):
        (tmp_path / 'a.json').write_text('{}', encoding='utf-8')
        (tmp_path / 'b.json').write_text('{}', encoding='utf-8')
        (tmp_path / 'c.txt').write_text('not json', encoding='utf-8')  # ignored
        result = _list_workflows(str(tmp_path))
        names = [w['name'] for w in result]
        assert names == ['a', 'b']

    def test_sorted_by_name(self, tmp_path):
        (tmp_path / 'zeta.json').write_text('{}', encoding='utf-8')
        (tmp_path / 'alpha.json').write_text('{}', encoding='utf-8')
        result = _list_workflows(str(tmp_path))
        assert [w['name'] for w in result] == ['alpha', 'zeta']

    def test_returns_name_and_path(self, tmp_path):
        (tmp_path / 'wf.json').write_text('{}', encoding='utf-8')
        result = _list_workflows(str(tmp_path))
        assert len(result) == 1
        assert result[0]['name'] == 'wf'
        assert result[0]['path'] == str(tmp_path / 'wf.json')


# ---------------------------------------------------------------------------
# 3. Parameter injection
# ---------------------------------------------------------------------------


def _zimg_workflow():
    """Minimal zimg-style workflow: two CLIPTextEncode + KSampler with direct int dims."""
    return {
        '6': {
            'class_type': 'CLIPTextEncode',
            'inputs': {
                'text': 'positive prompt here'
            }
        },
        '7': {
            'class_type': 'CLIPTextEncode',
            'inputs': {
                'text': ''
            }
        },
        '8': {
            'class_type': 'KSampler',
            'inputs': {
                'width': 1024,
                'height': 1024,
                'seed': 12345,
                'steps': 20,
            }
        },
    }


def _flux2_workflow():
    """Minimal flux2-style workflow: PrimitiveStringMultiline + node-ref dims via PrimitiveInt."""
    return {
        '10': {
            'class_type': 'PrimitiveStringMultiline',
            'inputs': {
                'value': 'old prompt'
            }
        },
        '75:68': {
            'class_type': 'PrimitiveInt',
            'inputs': {
                'value': 512
            }
        },
        '75:69': {
            'class_type': 'PrimitiveInt',
            'inputs': {
                'value': 512
            }
        },
        '11': {
            'class_type': 'KSampler',
            'inputs': {
                'width': ['75:68', 0],
                'height': ['75:69', 0],
                'seed': 999,
            }
        },
    }


def _zimg_workflow_with_aspect():
    """zimg + CR Aspect Ratio node."""
    wf = _zimg_workflow()
    wf['9'] = {
        'class_type': 'CR Aspect Ratio',
        'inputs': {
            'aspect_ratio': '16:9',
            'swap_dimensions': 'On',
        }
    }
    return wf


class TestInjectParamsZimg:

    def test_prompt_injected_into_positive_node(self):
        wf = _zimg_workflow()
        _, report = _inject_params(wf, prompt='a red fox', seed=42)
        # Node "6" had non-empty text → it's the positive slot
        assert wf['6']['inputs']['text'] == 'a red fox'
        assert any('prompt → 6' in r for r in report)

    def test_negative_prompt_injected_into_second_clip(self):
        wf = _zimg_workflow()
        _, report = _inject_params(wf, prompt='cat', negative_prompt='blurry', seed=1)
        assert wf['7']['inputs']['text'] == 'blurry'
        assert any('negative → 7' in r for r in report)

    def test_width_height_override_direct_ints(self):
        wf = _zimg_workflow()
        _, report = _inject_params(wf, prompt='x', width=512, height=768, seed=0)
        assert wf['8']['inputs']['width'] == 512
        assert wf['8']['inputs']['height'] == 768

    def test_seed_injected(self):
        wf = _zimg_workflow()
        _, report = _inject_params(wf, prompt='x', seed=999)
        assert wf['8']['inputs']['seed'] == 999

    def test_random_seed_when_omitted(self):
        wf = _zimg_workflow()
        _, report = _inject_params(wf, prompt='x')
        # Seed should be a random int in [0, 2^32-1]
        assert isinstance(wf['8']['inputs']['seed'], int)
        assert 0 <= wf['8']['inputs']['seed'] < 2**32

    def test_aspect_ratio_forced_custom(self):
        wf = _zimg_workflow_with_aspect()
        _, report = _inject_params(wf, prompt='x', width=100, height=200, seed=5)
        assert wf['9']['inputs']['aspect_ratio'] == 'custom'
        assert wf['9']['inputs']['swap_dimensions'] == 'Off'


class TestInjectParamsFlux2:

    def test_prompt_injected_into_primitive(self):
        wf = _flux2_workflow()
        _, report = _inject_params(wf, prompt='a blue whale', seed=7)
        assert wf['10']['inputs']['value'] == 'a blue whale'
        assert any('prompt → 10 (PrimitiveStringMultiline)' in r for r in report)

    def test_width_height_override_via_node_refs(self):
        wf = _flux2_workflow()
        _, report = _inject_params(wf, prompt='x', width=832, height=1248, seed=0)
        assert wf['75:68']['inputs']['value'] == 832
        assert wf['75:69']['inputs']['value'] == 1248

    def test_seed_injected(self):
        wf = _flux2_workflow()
        _, report = _inject_params(wf, prompt='x', seed=42)
        assert wf['11']['inputs']['seed'] == 42


class TestInjectParamsCustomPromptField:
    """Custom text-encode nodes (e.g. TextEncodeQwenImage21) use a 'prompt' field."""

    @staticmethod
    def _qwen_style_workflow():
        return {
            '1': {
                'class_type': 'LoadImage',
                'inputs': {'image': 'test.png'},
            },
            '5': {
                'class_type': 'TextEncodeQwenImage21',
                'inputs': {
                    'prompt': 'extract the character',
                    'negative_prompt': '',
                    'resolution': 1024,
                    'clip': ['3', 0],
                    'images.image_1': ['2', 0],
                    'vae': ['4', 0],
                },
            },
            '14': {
                'class_type': 'KSampler',
                'inputs': {
                    'seed': 12368,
                    'steps': 8,
                    'cfg': 1,
                    'model': ['13', 0],
                    'positive': ['5', 0],
                    'negative': ['5', 1],
                    'latent_image': ['9', 0],
                },
            },
        }

    def test_prompt_injected_into_custom_node(self):
        wf = self._qwen_style_workflow()
        _, report = _inject_params(wf, prompt='remove background', seed=7)
        assert wf['5']['inputs']['prompt'] == 'remove background'
        assert any('prompt → 5 (TextEncodeQwenImage21)' in r for r in report)

    def test_negative_prompt_injected_into_same_node(self):
        wf = self._qwen_style_workflow()
        _, report = _inject_params(wf, prompt='ok', negative_prompt='blurry', seed=7)
        assert wf['5']['inputs']['prompt'] == 'ok'
        assert wf['5']['inputs']['negative_prompt'] == 'blurry'
        assert any('negative → 5 (negative_prompt field)' in r for r in report)

    def test_no_prompt_field_raises(self):
        """A workflow with no recognizable text node should still raise."""
        wf = {
            '1': {'class_type': 'LoadImage', 'inputs': {'image': 'x.png'}},
            '2': {'class_type': 'KSampler', 'inputs': {'seed': 1, 'steps': 4}},
        }
        with pytest.raises(ValueError, match='Could not inject prompt'):
            _inject_params(wf, prompt='test', seed=1)

    def test_node_ref_prompt_not_injected(self):
        """A 'prompt' field that is a node reference (list) should be skipped,
        causing a ValueError since no other text node exists."""
        wf = {
            '1': {
                'class_type': 'CustomNode',
                'inputs': {
                    'prompt': ['99', 0],  # node ref, not a string
                },
            },
        }
        with pytest.raises(ValueError, match='Could not inject prompt'):
            _inject_params(wf, prompt='test', seed=1)


class TestLoadWorkflowMeta:
    """_load_workflow_meta reads the .meta.json sidecar."""

    def test_returns_meta_dict(self, tmp_path):
        wf = tmp_path / 'mywf.json'
        wf.write_text('{"1": {}}')
        meta = tmp_path / 'mywf.meta.json'
        meta.write_text('{"prompt_node": "5", "prompt_field": "prompt"}')
        from agent_cascade.tools.image_gen import _load_workflow_meta
        result = _load_workflow_meta(str(wf))
        assert result == {'prompt_node': '5', 'prompt_field': 'prompt'}

    def test_missing_meta_returns_empty(self, tmp_path):
        wf = tmp_path / 'mywf.json'
        wf.write_text('{"1": {}}')
        from agent_cascade.tools.image_gen import _load_workflow_meta
        result = _load_workflow_meta(str(wf))
        assert result == {}

    def test_malformed_meta_returns_empty(self, tmp_path):
        wf = tmp_path / 'mywf.json'
        wf.write_text('{"1": {}}')
        meta = tmp_path / 'mywf.meta.json'
        meta.write_text('not json')
        from agent_cascade.tools.image_gen import _load_workflow_meta
        result = _load_workflow_meta(str(wf))
        assert result == {}


class TestInjectParamsMetaConfig:
    """_inject_params with prompt_config from the .meta.json sidecar."""

    @staticmethod
    def _qwen_wf():
        return {
            '5': {
                'class_type': 'TextEncodeQwenImage21',
                'inputs': {
                    'prompt': 'default',
                    'negative_prompt': '',
                },
            },
            '14': {'class_type': 'KSampler', 'inputs': {'seed': 0}},
        }

    def test_meta_config_targets_correct_node(self):
        wf = self._qwen_wf()
        cfg = {'prompt_node': '5', 'prompt_field': 'prompt'}
        _, report = _inject_params(wf, prompt='extract character', seed=1, prompt_config=cfg)
        assert wf['5']['inputs']['prompt'] == 'extract character'
        assert any('via meta' in r for r in report)

    def test_meta_config_negative_field(self):
        wf = self._qwen_wf()
        cfg = {'prompt_node': '5', 'prompt_field': 'prompt', 'negative_field': 'negative_prompt'}
        _, report = _inject_params(wf, prompt='ok', negative_prompt='blurry', seed=1, prompt_config=cfg)
        assert wf['5']['inputs']['prompt'] == 'ok'
        assert wf['5']['inputs']['negative_prompt'] == 'blurry'
        assert any('via meta' in r for r in report)

    def test_meta_duration_node_writes_seconds(self):
        """duration (seconds) → sidecar-pinned primitive node's value."""
        wf = self._qwen_wf()
        wf['188:132'] = {'class_type': 'PrimitiveFloat', 'inputs': {'value': 15.0}}
        cfg = {'prompt_node': '5', 'prompt_field': 'prompt', 'duration_node': '188:132'}
        _, report = _inject_params(wf, prompt='ok', seed=1, duration=8.0, prompt_config=cfg)
        assert wf['188:132']['inputs']['value'] == 8.0
        assert any('duration=8.0s' in r for r in report)

    def test_meta_duration_node_missing_ignored(self):
        """A duration_node absent from the workflow is reported, never fatal."""
        wf = self._qwen_wf()
        cfg = {'prompt_node': '5', 'prompt_field': 'prompt', 'duration_node': '99'}
        _, report = _inject_params(wf, prompt='ok', seed=1, duration=8.0, prompt_config=cfg)
        assert any('duration ignored' in r for r in report)

    def test_meta_size_selectors_get_aspect(self):
        """overrides.aspect_ratio → every sidecar-pinned ResolutionSelector."""
        wf = self._qwen_wf()
        wf['188:115'] = {'class_type': 'ResolutionSelector',
                         'inputs': {'aspect_ratio': '9:16 (Portrait Widescreen)',
                                    'megapixels': 0.3}}
        wf['188:291'] = {'class_type': 'ResolutionSelector',
                         'inputs': {'aspect_ratio': '9:16 (Portrait Widescreen)',
                                    'megapixels': 0.8}}
        cfg = {'prompt_node': '5', 'prompt_field': 'prompt',
               'size_selectors': ['188:115', '188:291']}
        _, report = _inject_params(wf, prompt='ok', seed=1,
                                   aspect_ratio='16:9 (Widescreen)', prompt_config=cfg)
        assert wf['188:115']['inputs']['aspect_ratio'] == '16:9 (Widescreen)'
        assert wf['188:291']['inputs']['aspect_ratio'] == '16:9 (Widescreen)'
        assert wf['188:115']['inputs']['megapixels'] == 0.3  # budget untouched
        assert any('aspect_ratio=16:9' in r for r in report)

    def test_meta_size_selector_unusable_reported(self):
        """A pinned selector missing/unusable is reported, never fatal."""
        wf = self._qwen_wf()
        cfg = {'prompt_node': '5', 'prompt_field': 'prompt', 'size_selectors': ['99']}
        _, report = _inject_params(wf, prompt='ok', seed=1,
                                   aspect_ratio='1:1 (Square)', prompt_config=cfg)
        assert any('aspect_ratio ignored' in r for r in report)

    def test_meta_config_missing_node_falls_back(self):
        """When the meta-specified node isn't in the workflow, auto-detect kicks in."""
        wf = {
            '1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'old'}},
        }
        cfg = {'prompt_node': '99', 'prompt_field': 'prompt'}
        _, report = _inject_params(wf, prompt='hello', seed=1, prompt_config=cfg)
        # Falls back to the CLIPTextEncode node
        assert wf['1']['inputs']['text'] == 'hello'
        assert any('falling back' in r for r in report)

    def test_no_config_no_meta_uses_autodetect(self):
        """Without prompt_config, standard auto-detection still works."""
        wf = {
            '1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'old'}},
        }
        _, report = _inject_params(wf, prompt='hello', seed=1)
        assert wf['1']['inputs']['text'] == 'hello'
        assert any('CLIPTextEncode' in r for r in report)


class TestInjectParamsEdgeCases:

    def test_all_empty_clip_nodes_first_becomes_positive(self):
        """When all CLIPTextEncode nodes have empty text, the first is used for positive."""
        wf = {
            '1': {
                'class_type': 'CLIPTextEncode',
                'inputs': {
                    'text': ''
                }
            },
            '2': {
                'class_type': 'CLIPTextEncode',
                'inputs': {
                    'text': ''
                }
            },
        }
        _, report = _inject_params(wf, prompt='test', negative_prompt='bad', seed=1)
        # First node (document order) gets the positive prompt
        assert wf['1']['inputs']['text'] == 'test'
        # Second node gets the negative prompt
        assert wf['2']['inputs']['text'] == 'bad'

    def test_single_clip_node_negative_ignored(self):
        """With only one CLIPTextEncode, negative prompt is silently ignored (no error)."""
        wf = {'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}
        _, report = _inject_params(wf, prompt='ok', negative_prompt='bad', seed=1)
        # Prompt goes to the only node; negative is dropped
        assert wf['1']['inputs']['text'] == 'ok'
        assert not any('negative' in r for r in report)

    def test_multiple_seed_nodes_all_updated(self):
        """Every node with a seed or noise_seed input gets the same seed."""
        wf = {
            '1': {
                'class_type': 'CLIPTextEncode',
                'inputs': {
                    'text': ''
                }
            },
            '2': {
                'class_type': 'KSampler',
                'inputs': {
                    'seed': 0,
                    'width': 512,
                    'height': 512
                }
            },
            '3': {
                'class_type': 'SomeOtherNode',
                'inputs': {
                    'noise_seed': 999
                }
            },
        }
        _, report = _inject_params(wf, prompt='x', seed=777)
        assert wf['2']['inputs']['seed'] == 777
        assert wf['3']['inputs']['noise_seed'] == 777


class TestInjectParamsErrors:

    def test_no_text_nodes_raises_value_error(self):
        wf = {'1': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}
        with pytest.raises(ValueError, match='Could not inject prompt'):
            _inject_params(wf, prompt='hello')

    def test_empty_workflow_raises(self):
        with pytest.raises(ValueError, match='Could not inject prompt'):
            _inject_params({}, prompt='hello')


# ---------------------------------------------------------------------------
# 4. ComfyUI client (_comfyui_generate) via httpx.MockTransport
# ---------------------------------------------------------------------------

FAKE_IMAGE_BYTES = b'\x89PNG\r\n\x1a\n' + b'fake image data'
PROMPT_ID = 'test-prompt-id-001'


def _make_comfyui_transport(complete_after_polls=1, status_str='success', include_image=True):
    """Build an httpx.MockTransport handler that simulates the ComfyUI API.

    Args:
        complete_after_polls: Number of /history polls before reporting completion.
        status_str: The status_str value returned in history (e.g. "error").
        include_image: Whether to include an image in the completed outputs.
    """
    state = {'poll_count': 0}

    def handler(request: httpx.Request) -> httpx.Response:
        # POST /prompt → submit
        if request.method == 'POST' and request.url.path == '/prompt':
            return httpx.Response(200, json={'prompt_id': PROMPT_ID})

        # GET /history/{id} → poll
        if request.method == 'GET' and request.url.path.startswith('/history/'):
            state['poll_count'] += 1
            if state['poll_count'] < complete_after_polls:
                # Not done yet — return empty history (no entry for this prompt_id)
                return httpx.Response(200, json={})

            outputs = {}
            if include_image and status_str != 'error':
                outputs = {'3': {'images': [{'filename': 'gen_00001.png', 'subfolder': '', 'type': 'output'},]}}

            return httpx.Response(200,
                                  json={
                                      PROMPT_ID: {
                                          'status': {
                                              'status_str': status_str,
                                              'completed': status_str != 'error'
                                          },
                                          'outputs': outputs,
                                      }
                                  })

        # GET /view?filename=... → download image bytes
        if request.method == 'GET' and request.url.path == '/view':
            return httpx.Response(200, content=FAKE_IMAGE_BYTES)

        return httpx.Response(404, text='Not found')

    return httpx.MockTransport(handler)


class TestComfyUIGenerate:

    def test_success_flow(self):
        transport = _make_comfyui_transport(complete_after_polls=1)
        client = httpx.Client(transport=transport)
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 42}}}

        with patch('agent_cascade.tools.image_gen.time.sleep'):  # skip real sleeps
            image_bytes, meta = _comfyui_generate('http://localhost:8188', wf, timeout=30, client=client)

        assert image_bytes == FAKE_IMAGE_BYTES
        assert meta == {'seed': 42}

    def test_server_unreachable_raises_runtime_error(self):
        """Simulate ConnectError by using a transport that raises."""

        def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError('Connection refused')

        client = httpx.Client(transport=httpx.MockTransport(failing_handler))
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}

        with pytest.raises(RuntimeError, match='not reachable'):
            _comfyui_generate('http://localhost:8188', wf, timeout=5, client=client)

    def test_timeout_when_never_completes(self):
        """Polling never returns a completed entry → TimeoutError."""

        # POST /prompt succeeds (returns prompt_id), but /history always returns {}
        # (no entry for the prompt_id) so the loop never sees completion.
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': PROMPT_ID})
            # /history always returns empty — prompt never appears
            return httpx.Response(200, json={})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}

        # Mock time so the deadline is reached after a few polls without real waiting.
        fake_now = [1000.0]

        def fake_time():
            return fake_now[0]

        def fake_sleep(secs):
            fake_now[0] += secs  # simulate elapsed time

        with patch('agent_cascade.tools.image_gen.time.time', side_effect=fake_time), \
             patch('agent_cascade.tools.image_gen.time.sleep', side_effect=fake_sleep):
            with pytest.raises(TimeoutError, match='timed out'):
                _comfyui_generate('http://localhost:8188', wf, timeout=5, client=client)

    def test_no_image_in_outputs_raises(self):
        """Completed but outputs have no images → RuntimeError."""
        transport = _make_comfyui_transport(complete_after_polls=1, include_image=False)
        client = httpx.Client(transport=transport)
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}

        with patch('agent_cascade.tools.image_gen.time.sleep'):
            with pytest.raises(RuntimeError, match='no image found in outputs'):
                _comfyui_generate('http://localhost:8188', wf, timeout=30, client=client)

    def test_comfyui_error_status_raises(self):
        """status_str == 'error' → RuntimeError with the error detail."""
        transport = _make_comfyui_transport(complete_after_polls=1, status_str='error')
        client = httpx.Client(transport=transport)
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}

        with patch('agent_cascade.tools.image_gen.time.sleep'):
            with pytest.raises(RuntimeError, match='ComfyUI generation error'):
                _comfyui_generate('http://localhost:8188', wf, timeout=30, client=client)

    def test_submit_non_200_raises(self):
        """POST /prompt returns 500 → RuntimeError."""
        transport = httpx.MockTransport(lambda req: httpx.Response(500, text='Internal Server Error'))
        client = httpx.Client(transport=transport)
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}

        with pytest.raises(RuntimeError, match='submission failed'):
            _comfyui_generate('http://localhost:8188', wf, timeout=5, client=client)

    def test_transient_polling_error_recovers(self):
        """A transient httpx.RequestError during polling is skipped; next poll succeeds."""
        state = {'poll_count': 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == 'POST' and request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': PROMPT_ID})
            if request.method == 'GET' and request.url.path.startswith('/history/'):
                state['poll_count'] += 1
                if state['poll_count'] == 1:
                    raise httpx.RequestError('Transient network hiccup')
                # Second poll succeeds with completion
                return httpx.Response(200,
                                      json={
                                          PROMPT_ID: {
                                              'status': {
                                                  'status_str': 'success',
                                                  'completed': True
                                              },
                                              'outputs': {
                                                  '3': {
                                                      'images': [{
                                                          'filename': 'out.png',
                                                          'subfolder': '',
                                                          'type': 'output'
                                                      },]
                                                  }
                                              },
                                          }
                                      })
            if request.method == 'GET' and request.url.path == '/view':
                return httpx.Response(200, content=FAKE_IMAGE_BYTES)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}

        with patch('agent_cascade.tools.image_gen.time.sleep'):
            image_bytes, meta = _comfyui_generate('http://localhost:8188', wf, timeout=30, client=client)

        assert image_bytes == FAKE_IMAGE_BYTES

    def test_cancel_check_raises_before_submit(self):
        """A cancel_check already True raises MediaGenCancelled BEFORE the /prompt POST,
        so a terminate does not submit an orphaned GPU job (mirrors the video R2 gate)."""
        posts = {'n': 0}

        def handler(request: httpx.Request):
            if request.method == 'POST':
                posts['n'] += 1
            return httpx.Response(200, json={'prompt_id': PROMPT_ID})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}
        with pytest.raises(MediaGenCancelled):
            _comfyui_generate('http://localhost:8188', wf, timeout=900,
                              client=client, cancel_check=lambda: True)
        assert posts['n'] == 0  # never submitted

    def test_cancel_check_breaks_poll_loop(self):
        """cancel_check False on the pre-submit check then True between polls raises
        MediaGenCancelled after ONE loop iteration — not after the full 900s walk."""
        transport = _make_comfyui_transport(complete_after_polls=999)  # never completes
        client = httpx.Client(transport=transport)
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}
        calls = {'n': 0}

        def cancel():
            calls['n'] += 1
            return calls['n'] > 1  # False on pre-submit, True on the first loop check

        with patch('agent_cascade.tools.image_gen.time.sleep'):
            with pytest.raises(MediaGenCancelled):
                _comfyui_generate('http://localhost:8188', wf, timeout=900,
                                  client=client, cancel_check=cancel)
        # pre-submit + one in-loop check = 2 calls; broke early, not at the timeout.
        assert calls['n'] == 2

    def test_dead_server_fails_fast(self):
        """Every /history poll is a connection failure. After exactly
        MAX_CONSECUTIVE_ERRORS of them the loop raises a RuntimeError naming the
        dead-server condition — it does NOT keep polling to the 900s timeout."""
        attempts = {'n': 0}

        def dead(request: httpx.Request):
            if request.method == 'POST' and request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': PROMPT_ID})
            attempts['n'] += 1
            raise httpx.ConnectError('connection refused')  # RequestError subclass

        client = httpx.Client(transport=httpx.MockTransport(dead))
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}
        with patch('agent_cascade.tools.image_gen.time.sleep'):
            with pytest.raises(RuntimeError, match='became unreachable mid-render'):
                _comfyui_generate('http://localhost:8188', wf, timeout=900, client=client)
        assert attempts['n'] == MAX_CONSECUTIVE_ERRORS

    def test_dead_server_transient_error_resets_counter(self):
        """Transient /history failures must NOT accumulate across a reachable poll.
        Pattern: (N-1) failures, ONE reachable-but-running 200 (resets), ONE more
        failure, then completion. Without the reset the trailing failure would be the
        15th consecutive one and trip the fail-fast; with it the render completes.
        This is the discriminating control proving the fail-fast is not over-eager."""
        history_calls = {'n': 0}

        def handler(request: httpx.Request):
            if request.method == 'POST' and request.url.path == '/prompt':
                return httpx.Response(200, json={'prompt_id': PROMPT_ID})
            if request.method == 'GET' and request.url.path == '/view':
                return httpx.Response(200, content=FAKE_IMAGE_BYTES)
            if request.method == 'GET' and request.url.path.startswith('/history/'):
                history_calls['n'] += 1
                n = history_calls['n']
                if n <= MAX_CONSECUTIVE_ERRORS - 1:          # 14 transient failures
                    raise httpx.ConnectError('blip')
                if n == MAX_CONSECUTIVE_ERRORS:              # reachable → RESET the counter
                    return httpx.Response(200, json={
                        PROMPT_ID: {'status': {'completed': False}, 'outputs': {}}})
                if n == MAX_CONSECUTIVE_ERRORS + 1:          # one more failure after reset
                    raise httpx.ConnectError('blip2')
                return httpx.Response(200, json={
                    PROMPT_ID: {'status': {'completed': True},
                                'outputs': {'3': {'images': [{
                                    'filename': 'out.png', 'subfolder': '',
                                    'type': 'output'}]}}}})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        wf = {'8': {'class_type': 'KSampler', 'inputs': {'seed': 1}}}
        with patch('agent_cascade.tools.image_gen.time.sleep'):
            image_bytes, meta = _comfyui_generate('http://localhost:8188', wf,
                                                  timeout=900, client=client)
        assert image_bytes == FAKE_IMAGE_BYTES


# ---------------------------------------------------------------------------
# 5. Config access
# ---------------------------------------------------------------------------


class TestImageGenConfig:

    def test_no_config_file_returns_empty(self, fake_config_path):
        """When the config file doesn't exist, _get_image_gen_config returns {}."""
        assert not fake_config_path.exists()
        result = _get_image_gen_config()
        assert result == {}

    def test_valid_config_file(self, fake_config_path):
        cfg = {'url': 'http://localhost:8188', 'timeout': 60, 'default_workflow': '/wf.json'}
        fake_config_path.write_text(json.dumps(cfg), encoding='utf-8')
        result = _get_image_gen_config()
        assert result['url'] == 'http://localhost:8188'
        assert result['timeout'] == 60
        assert result['default_workflow'] == '/wf.json'

    def test_malformed_json_returns_empty(self, fake_config_path):
        fake_config_path.write_text('{{{not json', encoding='utf-8')
        result = _get_image_gen_config()
        assert result == {}

    def test_non_dict_json_returns_empty(self, fake_config_path):
        fake_config_path.write_text('[1, 2, 3]', encoding='utf-8')
        result = _get_image_gen_config()
        assert result == {}

    def test_cache_invalidation(self, fake_config_path):
        # Write initial config
        fake_config_path.write_text(json.dumps({'url': 'http://old'}), encoding='utf-8')
        assert _get_image_gen_config()['url'] == 'http://old'

        # Change the file — cache should still return old value within TTL
        fake_config_path.write_text(json.dumps({'url': 'http://new'}), encoding='utf-8')
        assert _get_image_gen_config()['url'] == 'http://old'  # cached

        # Bust the cache
        _invalidate_image_gen_config()
        assert _get_image_gen_config()['url'] == 'http://new'


# ---------------------------------------------------------------------------
# 6. Return format (end-to-end via mocked SVG path)
# ---------------------------------------------------------------------------


class TestReturnFormat:

    def test_svg_path_returns_content_items(self):
        """SVG prompt → [ContentItem(image=...), ContentItem(text=feedback)]."""
        tool = ImageGen()
        svg = '<svg width="200" height="100"><rect width="200" height="100"/></svg>'

        with patch('agent_cascade.tools.image_gen._render_svg_to_png_bytes',
                   return_value=b'fake_png_bytes') as mock_render, \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/imggen_test.png') as mock_save:

            result = tool.call({'prompt': svg})

        # Verify render was called with the SVG
        mock_render.assert_called_once_with(svg)
        # Verify save was called with the rendered bytes
        mock_save.assert_called_once_with(image_source=b'fake_png_bytes', source_name='svg_render')

        # Verify return shape (feedback matches the ComfyUI path: absolute path + dims).
        assert isinstance(result, list)
        assert len(result) == 2
        assert isinstance(result[0], ContentItem)
        assert result[0].image == '/tmp/media/imggen_test.png'
        assert result[0].text is None
        # The SVG render is fully local (no LLM produced a real description), so the image
        # item is left UNCAPTIONED — the return path generates a genuine vision caption for
        # it, same as any other image. Only the separate text item carries the descriptive line.
        assert getattr(result[0], 'caption', None) is None
        assert isinstance(result[1], ContentItem)
        assert 'Generated image' in result[1].text
        assert '/tmp/media/imggen_test.png' in result[1].text
        assert '200x100' in result[1].text
        assert 'source=svg' in result[1].text

    def test_svg_image_item_uncaptioned_so_return_path_captions_it(self):
        """The SVG render is fully local (no LLM produced a real description), so the image
        item is left uncaptioned. The router's return-path guard (_has_uncaptioned_images)
        therefore returns True and caption_images() generates a genuine vision caption for it
        — same treatment as any other image. (Per product requirement: SVG output still needs
        a real caption, not just the descriptive line.)"""
        from agent_cascade.api_router_pkg.router import APIRouter

        tool = ImageGen()
        svg = '<svg width="200" height="100"><rect width="200" height="100"/></svg>'
        with patch('agent_cascade.tools.image_gen._render_svg_to_png_bytes',
                   return_value=b'fake_png_bytes'), \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/imggen_test.png'):
            result = tool.call({'prompt': svg})

        # Wrap the tool result in a FUNCTION message (as _assemble_tool_result does) and
        # confirm the guard STILL flags it as needing captioning (return path will caption).
        from agent_cascade.llm.schema import FUNCTION, Message
        fn_msg = Message(role=FUNCTION, name='image_gen', content=list(result))
        assert APIRouter._has_uncaptioned_images([fn_msg]) is True

    def test_comfyui_image_item_uncaptioned_so_return_path_captions_it(self):
        """Regression: the ComfyUI path returns the image item UNCAPTIONED (no eager
        captioning), so _has_uncaptioned_images is True and the router's return path
        auto-generates a genuine vision caption on demand — same as the SVG path."""
        from agent_cascade.api_router_pkg.router import APIRouter
        from agent_cascade.llm.schema import FUNCTION, Message

        tool = ImageGen()
        result = self._run_text_prompt_with_caption(tool)
        fn_msg = Message(role=FUNCTION, name='image_gen', content=list(result))
        assert APIRouter._has_uncaptioned_images([fn_msg]) is True

    def test_missing_prompt_raises_validation_error(self):
        """Missing required 'prompt' → clean ERROR ContentItem (not a crash).

        (BUG_0022/BUG_0024: BaseTool._verify_json_format_args now converts
        required-missing ValidationErrors into a friendly ValueError; ImageGen.call
        catches it and returns an ERROR ContentItem so the model sees a normal tool result.)
        """
        tool = ImageGen()
        result = tool.call({})
        assert len(result) == 1
        assert 'ERROR' in result[0].text
        assert 'prompt' in result[0].text

    def test_empty_prompt_returns_error(self):
        tool = ImageGen()
        result = tool.call({'prompt': '   '})
        assert len(result) == 1
        assert 'ERROR' in result[0].text

    def test_svg_render_import_error(self):
        """cairosvg not installed → ImportError caught and returned as error message."""
        tool = ImageGen()
        svg = '<svg width="10" height="10"><rect/></svg>'
        with patch('agent_cascade.tools.image_gen._render_svg_to_png_bytes',
                   side_effect=ImportError('cairosvg is required')):
            result = tool.call({'prompt': svg})
        assert len(result) == 1
        assert 'ERROR' in result[0].text
        assert 'cairosvg' in result[0].text

    def test_svg_render_os_error(self):
        """Native library failure → OSError caught and returned as error message."""
        tool = ImageGen()
        svg = '<svg width="10" height="10"><rect/></svg>'
        with patch('agent_cascade.tools.image_gen._render_svg_to_png_bytes', side_effect=OSError('GTK3 not found')):
            result = tool.call({'prompt': svg})
        assert len(result) == 1
        assert 'ERROR' in result[0].text

    def test_svg_render_generic_error(self):
        """Malformed SVG → generic exception caught and returned as error."""
        tool = ImageGen()
        svg = '<svg width="10" height="10"><rect/></svg>'
        with patch('agent_cascade.tools.image_gen._render_svg_to_png_bytes', side_effect=ValueError('Invalid SVG')):
            result = tool.call({'prompt': svg})
        assert len(result) == 1
        assert 'ERROR' in result[0].text
        assert 'SVG parse/render error' in result[0].text

    def test_no_comfyui_url_returns_error(self, fake_config_path):
        """Text prompt with no URL configured → error message."""
        tool = ImageGen()
        # No config file → empty config → no URL
        result = tool.call({'prompt': 'a cat in a hat'})
        assert len(result) == 1
        assert 'No ComfyUI server configured' in result[0].text

    def test_workflow_file_not_found_returns_error(self, fake_config_path, tmp_path):
        """Nonexistent workflow path → error with available workflows listed."""
        cfg = {'url': 'http://localhost:8188', 'default_workflow': str(tmp_path / 'missing.json')}
        fake_config_path.write_text(json.dumps(cfg), encoding='utf-8')
        tool = ImageGen()
        result = tool.call({'prompt': 'a cat'})
        assert len(result) == 1
        assert 'Workflow file not found' in result[0].text

    def test_workflow_invalid_json_returns_error(self, fake_config_path, tmp_path):
        """Malformed workflow JSON → error message."""
        wf_file = tmp_path / 'bad.json'
        wf_file.write_text('not valid json {{{', encoding='utf-8')
        cfg = {'url': 'http://localhost:8188', 'default_workflow': str(wf_file)}
        fake_config_path.write_text(json.dumps(cfg), encoding='utf-8')
        tool = ImageGen()
        result = tool.call({'prompt': 'a cat'})
        assert len(result) == 1
        assert 'Invalid workflow JSON' in result[0].text

    def test_no_workflow_specified_returns_error(self, fake_config_path):
        """No workflow param and no default → error listing available workflows."""
        cfg = {'url': 'http://localhost:8188'}
        fake_config_path.write_text(json.dumps(cfg), encoding='utf-8')
        tool = ImageGen()
        result = tool.call({'prompt': 'a cat'})
        assert len(result) == 1
        assert 'No workflow specified' in result[0].text

    def test_text_prompt_success_returns_content_items(self, fake_config_path, tmp_path):
        """Full text-prompt path with mocked ComfyUI and media save."""
        # Set up config
        wf_file = tmp_path / 'wf.json'
        wf_file.write_text(json.dumps(_zimg_workflow()), encoding='utf-8')

        cfg = {'url': 'http://localhost:8188', 'timeout': 30, 'default_workflow': str(wf_file)}
        fake_config_path.write_text(json.dumps(cfg), encoding='utf-8')

        tool = ImageGen()

        # Mock the ComfyUI client and media save
        transport = _make_comfyui_transport(complete_after_polls=1)
        mock_client = httpx.Client(transport=transport)  # noqa: F841  (httpx.Client kept as statement)

        with patch('agent_cascade.tools.image_gen._comfyui_generate',
                   return_value=(b'fake_bytes', {'seed': 42})) as mock_gen, \
             patch('agent_cascade.tools.image_gen.save_image_to_media', \
                   return_value='/tmp/media/imggen_comfy.png') as mock_save:  # noqa: F841  (patch targets must stay bound)

            result = tool.call({'prompt': 'a cat', 'width': 512, 'height': 512})

        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0].image == '/tmp/media/imggen_comfy.png'
        # New feedback format: "Generated image: <path> (WxH, workflow=...)" — no prompt echo.
        assert 'Generated image' in result[1].text
        assert '/tmp/media/imggen_comfy.png' in result[1].text
        assert '512x512' in result[1].text
        # The prompt must NOT be echoed into the feedback (tool call already carries it).
        assert 'a cat' not in result[1].text

    def _run_text_prompt_with_caption(self, tool):
        """Drive the full text-prompt path with ComfyUI/media mocked.

        No captioning happens inside the tool anymore — the image item is returned
        uncaptioned and the router's return path captions it on demand."""
        wf_file = '/wf/test.json'
        with patch('agent_cascade.tools.image_gen._get_image_gen_config',
                   return_value={'url': 'http://comfyui:8188', 'timeout': 60,
                                 'default_workflow': wf_file}), \
              patch('agent_cascade.tools.image_gen._load_workflow',
                    return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
              patch('agent_cascade.tools.image_gen._inject_params',
                    side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
              patch('agent_cascade.tools.image_gen._comfyui_generate',
                    return_value=(b'fake_png', {'seed': 1})), \
              patch('agent_cascade.tools.image_gen.save_image_to_media',
                    return_value='/tmp/media/out.png'):
            return tool.call({'prompt': 'a cat', 'width': 512, 'height': 512})

    def test_comfyui_image_item_uncaptioned_and_text_carries_feedback(self):
        """The ComfyUI path leaves the image ContentItem uncaptioned (caption is None)
        so the router's return path auto-captions it on demand. The text feedback still
        carries the descriptive 'Generated image: ...' line for text-only agents and must
        NOT be a 'Caption:' line."""
        tool = ImageGen()
        result = self._run_text_prompt_with_caption(tool)

        assert len(result) == 2
        # Text feedback is just the generated-image line (no Caption: line).
        text = result[1].text
        assert 'Caption:' not in text
        assert text.startswith('Generated image: /tmp/media/out.png (512x512, workflow=')
        # The image item is intentionally left uncaptioned.
        assert result[0].image == '/tmp/media/out.png'
        assert getattr(result[0], 'caption', None) is None

    def test_comfyui_image_item_uncaptioned_regardless_of_vision_availability(self):
        """There is no captioning inside the tool, so the image item's caption is None
        regardless of whether a vision endpoint is available — the return-path guard
        (_has_uncaptioned_images) flags it and captions it on demand. No crash."""
        tool = ImageGen()
        result = self._run_text_prompt_with_caption(tool)

        assert len(result) == 2
        text = result[1].text
        assert 'Caption:' not in text
        assert text.startswith('Generated image: /tmp/media/out.png (512x512, workflow=')
        # No caption at all — the image is left uncaptioned for the return path.
        assert getattr(result[0], 'caption', None) is None

    def test_vram_save_succeeds_unload_fails_still_restores(self):
        """When save_instance_state succeeds but unload_all_models fails,
        the explicit final restore (called after media save) must still run."""
        tool = ImageGen()
        mock_instance = MagicMock()
        mock_instance._last_endpoint_config = {
            'state_save_enabled': True,
            'api_base': 'http://localhost:1234',
            'model': 'test-model',
        }

        with patch.object(tool, '_get_instance', return_value=mock_instance), \
             patch('agent_cascade.tools.image_gen._get_image_gen_config',
                   return_value={'url': 'http://comfyui:8188', 'timeout': 60,
                                 'default_workflow': '/wf/test.json'}), \
             patch('agent_cascade.tools.image_gen._load_workflow',
                   return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
             patch('agent_cascade.tools.image_gen._inject_params',
                   side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
             patch('agent_cascade.tools.image_gen._comfyui_generate',
                   return_value=(b'fake_png', {'seed': 1})), \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/vram_test.png'), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', return_value=True) as mock_save, \
             patch('agent_cascade.state_ops.unload_all_models', return_value=False), \
             patch('agent_cascade.state_ops.restore_instance_state') as mock_restore:

            result = tool.call({'prompt': 'vram test'})

        # Save was called
        mock_save.assert_called_once_with(mock_instance)
        # Restore was still attempted despite unload failure
        mock_restore.assert_called_once()
        # Tool still returned the image successfully
        assert isinstance(result, list)
        assert result[0].image == '/tmp/media/vram_test.png'

    def test_vram_save_fails_no_restore_attempted(self):
        """When save_instance_state returns False (failure), restore must NOT be called."""
        tool = ImageGen()
        mock_instance = MagicMock()
        mock_instance._last_endpoint_config = {
            'state_save_enabled': True,
            'api_base': 'http://localhost:1234',
            'model': 'test-model',
        }

        with patch.object(tool, '_get_instance', return_value=mock_instance), \
             patch('agent_cascade.tools.image_gen._get_image_gen_config',
                   return_value={'url': 'http://comfyui:8188', 'timeout': 60,
                                 'default_workflow': '/wf/test.json'}), \
             patch('agent_cascade.tools.image_gen._load_workflow',
                   return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
             patch('agent_cascade.tools.image_gen._inject_params',
                   side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
             patch('agent_cascade.tools.image_gen._comfyui_generate',
                   return_value=(b'fake_png', {'seed': 1})), \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/vram_test2.png'), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', return_value=False), \
             patch('agent_cascade.state_ops.restore_instance_state') as mock_restore:

            result = tool.call({'prompt': 'no vram save'})

        # Restore must NOT be called when save failed
        mock_restore.assert_not_called()
        # Tool still returned the image
        assert isinstance(result, list)
        assert result[0].image == '/tmp/media/vram_test2.png'

    def test_vram_media_save_fails_still_restores(self):
        """When save_image_to_media raises after state was saved, the error path must
        still restore so the agent's KV is not left dangling."""
        tool = ImageGen()
        mock_instance = MagicMock()
        mock_instance._last_endpoint_config = {
            'state_save_enabled': True,
            'api_base': 'http://localhost:1234',
            'model': 'test-model',
        }

        with patch.object(tool, '_get_instance', return_value=mock_instance), \
             patch('agent_cascade.tools.image_gen._get_image_gen_config',
                   return_value={'url': 'http://comfyui:8188', 'timeout': 60,
                                 'default_workflow': '/wf/test.json'}), \
             patch('agent_cascade.tools.image_gen._load_workflow',
                   return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
             patch('agent_cascade.tools.image_gen._inject_params',
                   side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
             patch('agent_cascade.tools.image_gen._comfyui_generate',
                   return_value=(b'fake_png', {'seed': 1})), \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   side_effect=OSError('disk full')), \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', return_value=True), \
             patch('agent_cascade.state_ops.unload_all_models', return_value=True), \
             patch('agent_cascade.state_ops.restore_instance_state') as mock_restore:

            result = tool.call({'prompt': 'media save fail'})

        # Restore was attempted on the media-save error path
        mock_restore.assert_called_once()
        # Tool returned an error (not a crash)
        assert isinstance(result, list)
        assert 'ERROR' in result[0].text


# ── BUG_0626: cooperative cancel in the standalone image_gen tool path ──────
# The image_gen tool builds its OWN caller (it does NOT route through
# ComfyUIBackend.run), so it wires a peek-based cancel_check from the pool and maps
# MediaGenCancelled to a NON-"failed" cancelled result while restoring VRAM. The
# `is True` guards keep a MagicMock pool inert (mirrors TestComfyUIBackendCancelHook
# in test_media_gen_video.py).


class TestImageGenToolCancel:

    def _cfg(self):
        return {'url': 'http://comfyui:8188', 'timeout': 60,
                'default_workflow': '/wf/test.json'}

    def test_wires_cancel_check_true_for_terminated_pool(self):
        # A pool reporting terminate (literal True) yields a cancel_check whose () is
        # True — proves the tool threaded the signal through and the guard is not
        # over-tightened. _comfyui_generate is mocked, so we inspect only the closure.
        pool = MagicMock()
        pool.has_terminate_tools_requested.return_value = True
        tool = ImageGen(agent_pool=pool)
        with patch.object(tool, '_get_instance', return_value=None), \
             patch('agent_cascade.tools.image_gen._get_image_gen_config', return_value=self._cfg()), \
             patch('agent_cascade.tools.image_gen._load_workflow',
                   return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
             patch('agent_cascade.tools.image_gen._inject_params',
                   side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
             patch('agent_cascade.tools.image_gen._comfyui_generate',
                   return_value=(b'fake_png', {'seed': 1})) as m_gen, \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/out.png'):
            tool.call({'prompt': 'a cat'}, agent_instance_name='instX')
        cancel_check = m_gen.call_args.kwargs.get('cancel_check')
        assert cancel_check is not None and cancel_check() is True

    def test_cancel_check_inert_for_magicmock_pool(self):
        # A plain MagicMock pool (auto-fabricated attrs) must stay inert: cancel_check()
        # is False. Load-bearing guard against the magicmock-pool-setting-truthy-default
        # trap — and it still runs the normal success path.
        tool = ImageGen(agent_pool=MagicMock())
        with patch.object(tool, '_get_instance', return_value=None), \
             patch('agent_cascade.tools.image_gen._get_image_gen_config', return_value=self._cfg()), \
             patch('agent_cascade.tools.image_gen._load_workflow',
                   return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
             patch('agent_cascade.tools.image_gen._inject_params',
                   side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
             patch('agent_cascade.tools.image_gen._comfyui_generate',
                   return_value=(b'fake_png', {'seed': 1})) as m_gen, \
             patch('agent_cascade.tools.image_gen.save_image_to_media',
                   return_value='/tmp/media/out.png'):
            result = tool.call({'prompt': 'a cat', 'width': 512, 'height': 512})
        cancel_check = m_gen.call_args.kwargs.get('cancel_check')
        assert cancel_check is not None and cancel_check() is False
        # Inert pool → normal success path (image item + text feedback).
        assert len(result) == 2
        assert result[0].image == '/tmp/media/out.png'

    def test_cancel_restores_vram_and_returns_nonfailed_string(self):
        # When _comfyui_generate raises MediaGenCancelled (the cooperative signal),
        # call() must restore VRAM and return a distinct NON-"failed" string.
        tool = ImageGen(agent_pool=MagicMock())
        mock_instance = MagicMock()
        mock_instance._last_endpoint_config = {
            'state_save_enabled': True, 'api_base': 'http://localhost:1234', 'model': 'm',
        }
        with patch.object(tool, '_get_instance', return_value=mock_instance), \
             patch('agent_cascade.tools.image_gen._get_image_gen_config', return_value=self._cfg()), \
             patch('agent_cascade.tools.image_gen._load_workflow',
                   return_value={'1': {'class_type': 'CLIPTextEncode', 'inputs': {'text': ''}}}), \
             patch('agent_cascade.tools.image_gen._inject_params',
                   side_effect=lambda wf, **kw: (wf, ['prompt → 1'])), \
             patch('agent_cascade.tools.image_gen._comfyui_generate',
                   side_effect=MediaGenCancelled('cancelled')) as m_gen, \
             patch('agent_cascade.tools.image_gen.save_image_to_media') as m_save, \
             patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
             patch('agent_cascade.state_ops.save_instance_state', return_value=True), \
             patch('agent_cascade.state_ops.unload_all_models', return_value=True), \
             patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a cat'})
        # cancel_check threaded through from the pool (Step-3 wiring).
        assert m_gen.call_args.kwargs.get('cancel_check') is not None
        # save happened → restore must fire on the cancelled path.
        m_restore.assert_called_once()
        # No image saved, and a distinct NON-"failed" cancelled string returned.
        m_save.assert_not_called()
        assert len(result) == 1
        text = result[0].text
        assert 'cancelled' in text.lower()
        assert 'failed' not in text.lower()
