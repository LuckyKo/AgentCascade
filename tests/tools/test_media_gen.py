"""Tests for the generic ``media_gen`` tool (increment 1: sdcpp + comfyui image).

Mirrors ``test_image_gen_sdcpp.py`` for the new backend-registry architecture.
Covers:
  * the backend registry (explicit dict, ``get_backend``/``resolve_backend``)
  * explicit-backend selection (no AUTO; single-type backends derive media_type)
  * the sdcpp backend wiring (preflight builds argv, run calls ``_sdcpp_generate``)
  * the VRAM ordering invariants V1-V9 (preflight strictly before VRAM; save→unload
    →run→restore; restore on every error path, NOT in finally; retry once after 2s)
  * the ``reference_file`` security seam (resolve_tool_path BEFORE any upload/subprocess)
  * the feedback/caption contract (config=..., backend=...; image uncaptioned)

All external I/O is mocked. No binary execution, no network. The opt-in real
smoke test lives in ``test_media_gen_sdcpp_smoke.py`` (a later increment).
"""

import json
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.tools.media_gen import (
    MediaGen,
    _invalidate_media_gen_config,
)
from agent_cascade.tools.media_backends import (
    BACKENDS,
    get_backend,
    resolve_backend,
)
from agent_cascade.tools.media_backends.base import (
    MEDIA_TYPES, MediaRequest, MediaGenCancelled,
)
from agent_cascade.tools.media_backends.sdcpp import SdcppBackend
from agent_cascade.tools.media_backends.comfyui import ComfyUIBackend, _infer_media_type
from agent_cascade.tools.media_backends.kobold_tts import KoboldTTSBackend
from agent_cascade.tools.media_backends.chatterbox import ChatterboxBackend
from agent_cascade.tools.media_backends.svg2png import Svg2PngBackend
from agent_cascade.tools.image_gen import _fmt_elapsed


@pytest.fixture(autouse=True)
def _bust_config_cache():
    """Ensure the media_gen config cache is clean before and after every test."""
    _invalidate_media_gen_config()
    yield
    _invalidate_media_gen_config()


# ── helpers ──────────────────────────────────────────────────────────────────

def _mg_cfg(**over):
    """A full media_gen config (all three backend blocks + media_types ownership)."""
    cfg = {
        'comfyui': {
            'url': 'http://127.0.0.1:8188',
            'workflow_dir': r'C:\workflows',
            'default_workflow': r'C:\workflows\flux2_t2i_9b_API.json',
            'timeout': 180,
            'media_types': {'image': ['flux2_t2i_9b_API', 'zimg_turbo_API'],
                            'video': [], 'audio': []},
        },
        'sdcpp': {
            'binary': r'C:\bin\sd-cli.exe',
            'models_dir': r'C:\models',
            'config_dir': r'C:\configs',
            'default_sdcpp_config': 'z_image_turbo',
            'timeout': 900,
            'media_types': {'image': ['anima', 'flux2_klein_9b', 'z_image_turbo']},
        },
        'kobold_tts': {
            'timeout': 300,
            'media_types': {'audio': ['kokoro_default']},
        },
        'chatterbox': {
            'python': r'C:\py\python.exe',
            'cli_script': r'C:\cli\chatterbox_tts.py',
            'config_dir': r'C:\tts',
            'default_config': 'chatterbox_default',
            'timeout': 600,
            'media_types': {'audio': ['chatterbox_default']},
        },
    }
    cfg.update(over)
    return cfg


def _resolved_config():
    return {
        'diffusion_model': r'C:\models\c.safetensors',
        'vae': r'C:\models\v.safetensors', 'steps': 20, 'cfg_scale': 7.0,
        'width': 512, 'height': 512, 'sampler': 'euler_a', 'guidance': None,
    }


def _fake_instance():
    inst = MagicMock()
    inst._last_endpoint_config = {
        'state_save_enabled': True,
        'api_base': 'http://localhost:1234',
        'model': 'test-model',
    }
    return inst




def _wire_instance(tool, inst):
    """Resolve ``inst`` through the real MediaGen._get_instance (agent_pool lookup).

    A caller-set pool is kept (its get_instance is wired to ``inst``) so pool
    branches (held-slot restore, caption router) still see it. When no pool was
    set, a self-clearing pool returns ``inst`` once, then detaches so the
    pool-None restore fallback (restore_instance_state) is exercised.
    """
    pool = getattr(tool, 'agent_pool', None)
    if pool is not None:
        pool.get_instance.return_value = inst
        return pool

    class _SelfClearingPool:
        def get_instance(self, name):
            tool.agent_pool = None
            return inst

    tool.agent_pool = _SelfClearingPool()
    return tool.agent_pool

def _fake_run_write_bytes(data=b'\x89PNG-fake-bytes'):
    """A subprocess.run stand-in that writes ``data`` to the -o path, rc=0."""
    def _run(argv, **kwargs):
        out = argv[argv.index('-o') + 1]
        with open(out, 'wb') as f:
            f.write(data)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b'', stderr=b'')
    return _run


def _req(**over):
    """Build a MediaRequest with the full config baked in."""
    req = MediaRequest(
        media_type='', backend_id='', config_name=None,
        prompt='a red cube', negative_prompt='',
        config=_mg_cfg(), agent_pool=None,
    )
    for k, v in over.items():
        setattr(req, k, v)
    return req


@pytest.fixture
def sdcpp_cfg(tmp_path):
    """A full media_gen config whose sdcpp.binary is a REAL temp file so the
    ``is_file()`` guard inside ``_sdcpp_generate`` passes (mirrors image_gen's fixture)."""
    bin_path = tmp_path / 'sd-cli.exe'
    bin_path.write_text('fake binary')
    cfg = _mg_cfg()
    cfg['sdcpp']['binary'] = str(bin_path)
    return cfg


@pytest.fixture
def chatterbox_cfg(tmp_path):
    """A media_gen config whose chatterbox python/cli_script/reference are REAL
    temp files so the ``is_file()`` guards inside ``preflight`` pass (mirrors
    ``sdcpp_cfg``). Yields ``(cfg, py, cli, ref)`` so tests can assert against
    the concrete paths."""
    py = tmp_path / 'python.exe'
    py.write_text('interp')
    cli = tmp_path / 'chatterbox_tts.py'
    cli.write_text('cli')
    ref = tmp_path / 'ref.wav'
    ref.write_bytes(b'RIFF\x00\x00\x00\x00WAVE')
    cfg = {'chatterbox': {
        'python': str(py), 'cli_script': str(cli),
        'config_dir': str(tmp_path), 'default_config': 'chatterbox_default',
        'timeout': 600, 'media_types': {'audio': ['chatterbox_default']},
    }}
    return cfg, py, cli, ref


# The shared fixture must mirror what ``preflight`` guarantees — including the
# child-process contract keys (see the ``test_run_without_contract_keys_*`` case
# for the .get()→None inherit path that older/hand-built payloads take).
_CHATTERBOX_REPO = 'C:/fake/Chatterbox-TTS-Server'
_CHATTERBOX_HF_HOME = _CHATTERBOX_REPO + '/models'


def _prepared_chatterbox_req():
    """A MediaRequest with ``prepared`` state set, for the ``run()`` tests.

    The ``test_run_*`` cases differ only in the ``run_registered_subprocess`` payload
    they patch, so the request + prepared block is shared here. The block mirrors
    what ``preflight`` guarantees — argv/timeout/ext/config_name PLUS the child-process
    contract (``env``/``cwd``).
    """
    req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                      prompt='x', negative_prompt='', config={}, agent_pool=None)
    req.prepared = {'argv': ['py', 'cli'], 'timeout': 600, 'ext': 'mp3',
                    'config_name': 'chatterbox_default',
                    'cwd': _CHATTERBOX_REPO,
                    'env': {**os.environ, 'HF_HOME': _CHATTERBOX_HF_HOME,
                            'HF_HUB_CACHE': _CHATTERBOX_HF_HOME,
                            'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
                            'HF_HUB_DISABLE_TELEMETRY': '1'}}
    return req


# ── registry + explicit-backend selection (pure, no VRAM) ────────────────────

class TestMediaGenRegistry:
    def test_registry_populated(self):
        assert set(BACKENDS) == {'sdcpp', 'comfyui', 'kobold_tts', 'chatterbox',
                                 'voice_to_text', 'audiocpp_tts', 'acemusic', 'svg2png'}

    def test_manifest_matches_registry(self):
        """T12: composed manifest == registry, same order (guards the empty-manifest trap)."""
        from agent_cascade.tools.media_backends import BACKEND_MANIFEST, manifest_ids
        assert manifest_ids() == list(BACKENDS)
        assert set(BACKEND_MANIFEST) == set(BACKENDS)

    def test_get_backend(self):
        assert get_backend('sdcpp') is SdcppBackend or get_backend('sdcpp').id == 'sdcpp'
        assert get_backend('nope') is None

    def test_explicit_backend_wins(self):
        req = _req(backend_id='sdcpp')
        assert resolve_backend(req).id == 'sdcpp'

    def test_explicit_backend_wrong_type_errors(self):
        req = _req(backend_id='sdcpp', media_type='audio')
        with pytest.raises(RuntimeError) as e:
            resolve_backend(req)
        msg = str(e.value)
        assert 'cannot produce' in msg

    def test_unknown_backend_errors(self):
        req = _req(backend_id='bogus')
        with pytest.raises(RuntimeError) as e:
            resolve_backend(req)
        msg = str(e.value)
        assert 'unknown backend' in msg

    # ── explicit backend is required; single-type backends derive media_type ──
    def test_explicit_backend_kobold_tts(self):
        req = _req(backend_id='kobold_tts')
        assert resolve_backend(req).id == 'kobold_tts'
        assert req.media_type == 'audio'

    def test_explicit_backend_sdcpp_derives_image(self):
        req = _req(backend_id='sdcpp')
        assert resolve_backend(req).id == 'sdcpp'
        assert req.media_type == 'image'

    def test_no_backend_errors(self):
        req = _req()
        with pytest.raises(RuntimeError) as e:
            resolve_backend(req)
        msg = str(e.value)
        assert 'no backend specified' in msg

    def test_media_type_vocabulary_is_three(self):
        assert MEDIA_TYPES == ('image', 'video', 'audio')

    def test_server_url_capability_is_removed(self):
        """Capability removal: an agent must not be able to retarget a media backend's
        server per call (unvalidated SSRF + local-file exfiltration via ComfyUI upload).
        The drift guard pins key-set *equality*, so re-adding the key on BOTH sides
        satisfies it — the absence is pinned here.
        The live config key `comfyui.url` (FieldSpec) is a different thing and must stay."""
        from agent_cascade.prompts.dna import TOOL_METADATA
        from agent_cascade.tools.media_backends import BACKEND_MANIFEST
        assert 'server_url' not in MediaGen.parameters['properties']
        assert 'server_url' not in TOOL_METADATA['media_gen']['parameters']
        for m in BACKEND_MANIFEST.values():
            assert 'server_url' not in m['agent_args'], \
                f"server_url found in {m['label']} agent_args"


# ── sdcpp backend wiring (mocked) ────────────────────────────────────────────

class TestSdcppBackendWiring:
    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config/_sdcpp_argv are private image_gen helpers with no public injection point; assertions are on observable req.prepared argv/config_name')
    def test_preflight_builds_argv(self):
        req = _req(backend_id='sdcpp')
        with patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config',
                   return_value=_resolved_config()), \
             patch('agent_cascade.tools.media_backends.sdcpp._sdcpp_argv',
                   return_value=['sd-cli', '-p', 'a red cube', '-o', 'x.png']):
            SdcppBackend().preflight(req)
        assert req.prepared['argv'] == ['sd-cli', '-p', 'a red cube', '-o', 'x.png']
        assert req.prepared['config_name'] == 'z_image_turbo'

    def test_reference_file_rejected_for_sdcpp(self):
        req = _req(backend_id='sdcpp', reference_file=r'C:\models\ref.png')
        with pytest.raises(RuntimeError) as e:
            SdcppBackend().preflight(req)
        msg = str(e.value)
        assert 'stable-diffusion.cpp backend' in msg

    @pytest.mark.blackbox_exempt('JWB: _sdcpp_generate is a private image_gen helper; run() is a thin delegation to it with no public injection point; assertions are on the returned MediaResult')
    def test_run_returns_png_bytes(self):
        req = _req(backend_id='sdcpp')
        req.prepared = {'argv': ['sd-cli', '-o', 'x.png'], 'timeout': 900}
        with patch('agent_cascade.tools.media_backends.sdcpp._sdcpp_generate',
                   return_value=b'\x89PNG-bytes'):
            res = SdcppBackend().run(req)
        assert res.data == b'\x89PNG-bytes'
        assert res.ext == 'png'


# ── svg2png backend wiring (file-read + raw-SVG input modes) ──────────────────

class TestSvg2PngBackend:
    @pytest.mark.blackbox_exempt('JWB: resolve_tool_path is the security seam imported into the svg2png module; patching its module namespace is the only seam; assertion is on observable req.prepared svg_text')
    def test_preflight_reads_reference_file(self, tmp_path):
        svg = tmp_path / 'art.svg'
        svg.write_text('<svg><rect/></svg>', encoding='utf-8')
        req = _req(backend_id='svg2png', prompt='', reference_file=str(svg))
        with patch('agent_cascade.tools.media_backends.svg2png.resolve_tool_path',
                   return_value=svg):
            Svg2PngBackend().preflight(req)
        assert req.prepared['svg_text'] == '<svg><rect/></svg>'

    def test_preflight_uses_prompt_when_no_reference_file(self):
        req = _req(backend_id='svg2png', prompt='<svg><circle/></svg>')
        Svg2PngBackend().preflight(req)
        assert req.prepared['svg_text'] == '<svg><circle/></svg>'

    def test_preflight_neither_input_errors(self):
        req = _req(backend_id='svg2png', prompt='')
        with pytest.raises(RuntimeError) as e:
            Svg2PngBackend().preflight(req)
        msg = str(e.value)
        assert 'requires either reference_file' in msg

    def test_preflight_rejects_non_svg_reference_file(self, tmp_path):
        txt = tmp_path / 'art.txt'
        txt.write_text('not svg', encoding='utf-8')
        req = _req(backend_id='svg2png', prompt='', reference_file=str(txt))
        with pytest.raises(RuntimeError) as e:
            Svg2PngBackend().preflight(req)
        msg = str(e.value)
        assert 'must be a .svg file' in msg

    def test_call_reaches_preflight_without_prompt(self):
        # Regression for the caller gate: svg2png opts into prompt_optional_with_reference_file,
        # so a request with NO prompt must reach preflight's "neither" error — NOT be rejected
        # by the blanket "prompt is required" check that guards every other media backend.
        tool = MediaGen()
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value={}):
            result = tool.call({'backend': 'svg2png'})
        assert 'requires either reference_file' in result[0].text


# ── chatterbox one-shot CLI backend wiring (no live generation) ───────────────

class TestChatterboxBackendWiring:
    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader and resolve_tool_path is the security seam; assertions are on observable req.prepared / rejection and the seam call')
    def test_preflight_builds_argv(self, chatterbox_cfg):
        cfg, py, cli, ref = chatterbox_cfg
        req = MediaRequest(
            media_type='', backend_id='chatterbox', config_name=None,
            prompt='hello', negative_prompt='', config=cfg, agent_pool=None,
            reference_file=str(ref), overrides={'temperature': 0.9},
        )
        # Voice config carries falsy-but-valid seed=0 / cfg_weight=0.0 and a
        # temperature that the explicit override must beat.
        voice = {'device': 'cuda', 'temperature': 0.8, 'exaggeration': 0.5,
                 'cfg_weight': 0.0, 'seed': 0, 'output_format': 'mp3'}
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value=voice), \
             patch('agent_cascade.tools.media_backends.chatterbox.resolve_tool_path',
                   return_value=ref):
            ChatterboxBackend().preflight(req)
        argv = req.prepared['argv']
        assert argv[:2] == [str(py), str(cli)]
        # single-token --flag=value form (dash-safe): value is fused into the token.
        assert argv[2] == '--text=hello'
        assert f'--reference={ref}' in argv
        # presence-gated falsy values MUST reach argv (not truthiness-gated).
        assert '--seed=0' in argv
        assert '--cfg-weight=0.0' in argv
        # explicit override beats the voice-config value.
        assert '--temperature=0.9' in argv
        assert req.prepared['ext'] == 'mp3'
        assert req.prepared['config_name'] == 'chatterbox_default'
        # Child-process contract (the HF-cache fix): env/cwd are stashed alongside
        # argv so run() can hand them to run_registered_subprocess. Default cache root is the
        # CLI script's parent dir + 'models' (mirrors the repo's own launcher).
        assert req.prepared['cwd'] == str(cli.parent)
        env = req.prepared['env']
        models = str(cli.parent / 'models')
        assert env['HF_HOME'] == models
        assert env['HF_HUB_CACHE'] == models
        assert env['HF_HUB_OFFLINE'] == '1'
        assert env['TRANSFORMERS_OFFLINE'] == '1'
        assert env['HF_HUB_DISABLE_TELEMETRY'] == '1'
        # env= REPLACES the child environment, so every host var we do not
        # deliberately override must survive intact (PATH is what pydub→FFmpeg
        # needs for the mp3 encode).
        overridden = {'HF_HOME', 'HF_HUB_CACHE', 'HF_HUB_OFFLINE',
                      'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'}
        for k, v in os.environ.items():
            if k not in overridden:
                assert env[k] == v
        assert 'PATH' in env

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader with no public injection point; assertions are on observable req.prepared / rejection')
    def test_missing_reference_file_raises(self, chatterbox_cfg):
        # Chatterbox voice cloning ALWAYS needs a reference; preflight must reject
        # its absence BEFORE any subprocess.
        cfg, py, cli, ref = chatterbox_cfg
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=None)
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={}):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().preflight(req)
        msg = str(e.value)
        assert "requires a 'reference_file'" in msg

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader and resolve_tool_path is the security seam; assertions are on observable req.prepared / rejection and the seam call')
    def test_default_voice_autosupplies_reference_file(self, chatterbox_cfg):
        # No reference_file passed, but voices_dir + default_voice are configured:
        # preflight must auto-supply the reference by joining voices_dir/default_voice
        # and hand THAT path to the SECURITY seam. The stub ignores its argument, so
        # assert_called_with proves the load-bearing join (not the stub's return value).
        from pathlib import Path
        cfg, py, cli, ref = chatterbox_cfg
        cfg['chatterbox']['voices_dir'] = str(ref.parent)
        cfg['chatterbox']['default_voice'] = ref.name
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=None)
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={}), \
              patch('agent_cascade.tools.media_backends.chatterbox.resolve_tool_path',
                    return_value=ref) as rtp:
            ChatterboxBackend().preflight(req)
        # Assert the exact joined path was passed to resolve_tool_path (the
        # absolute-voices_dir branch), not the stub's return value.
        expected = str(Path(cfg['chatterbox']['voices_dir']) / cfg['chatterbox']['default_voice'])
        rtp.assert_called_once_with(expected, mode='ro', agent_pool=None)

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader, _project_root is a private helper, and resolve_tool_path is the security seam; assertions are on the observable seam call argument')
    def test_default_voice_relative_voices_dir_resolves_project_root(self, chatterbox_cfg):
        # A RELATIVE voices_dir must resolve against the project root, not the CWD.
        # The stub ignores its argument, so assert_called_with proves the exact
        # string handed to the SECURITY seam (the load-bearing join, not the return).
        from agent_cascade.tools.media_backends.chatterbox import _project_root
        cfg, py, cli, ref = chatterbox_cfg
        cfg['chatterbox']['voices_dir'] = 'some/relative/voices'
        cfg['chatterbox']['default_voice'] = 'speaker_a.wav'
        expected = str(_project_root() / 'some/relative/voices' / 'speaker_a.wav')
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=None)
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={}), \
              patch('agent_cascade.tools.media_backends.chatterbox.resolve_tool_path',
                    return_value=ref) as rtp:
            ChatterboxBackend().preflight(req)
        rtp.assert_called_once_with(expected, mode='ro', agent_pool=None)

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader with no public injection point; assertions are on observable req.prepared / rejection')
    def test_auto_supplied_voice_outside_allowed_paths_names_config_keys(self, chatterbox_cfg):
        # The auto-supplied reference must clear the SECURITY seam. When voices_dir
        # (the fixture's tmp_path) is outside the allowed dirs, the error must name
        # the config keys — NOT reference_file, which the agent never passed.
        # resolve_tool_path is NOT patched: this drives the real agent_pool=None
        # fallback, which rejects any path outside DEFAULT_WORKSPACE.
        cfg, py, cli, ref = chatterbox_cfg
        cfg['chatterbox']['voices_dir'] = str(ref.parent)
        cfg['chatterbox']['default_voice'] = ref.name
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=None)
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={}):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().preflight(req)
        msg = str(e.value)
        assert 'not an allowed path' in msg
        assert 'default_voice' in msg and 'voices_dir' in msg

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader with no public injection point; assertions are on observable req.prepared / rejection')
    def test_no_reference_file_no_voices_dir_raises(self, chatterbox_cfg):
        # No reference_file AND no voices_dir configured: the error must name both
        # reference_file and the voices_dir/default_voice escape hatch.
        cfg, py, cli, ref = chatterbox_cfg
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=None)
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={}):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().preflight(req)
        msg = str(e.value)
        assert "requires a 'reference_file'" in msg
        assert 'voices_dir' in msg

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader with no public injection point; assertions are on observable req.prepared / rejection')
    def test_no_reference_file_voices_dir_no_default_raises(self, chatterbox_cfg):
        # voices_dir set but no default_voice: the error must name default_voice and
        # list the audio files actually available in the directory.
        cfg, py, cli, ref = chatterbox_cfg
        cfg['chatterbox']['voices_dir'] = str(ref.parent)
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=None)
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={}):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().preflight(req)
        msg = str(e.value)
        assert 'default_voice' in msg
        assert 'ref.wav' in msg

    @pytest.mark.blackbox_exempt('JWB: run_registered_subprocess is the subprocess transport boundary imported into the backend module; patching its module namespace is the only seam; assertions are on the returned MediaResult / rejection')
    def test_run_returns_mp3_bytes(self):
        req = _prepared_chatterbox_req()
        fake = subprocess.CompletedProcess(args=['py', 'cli'], returncode=0,
                                          stdout=b'\xff\xfb' + b'\x00' * 500, stderr=b'')
        with patch('agent_cascade.tools.media_backends.chatterbox.run_registered_subprocess',
                   return_value=fake):
            res = ChatterboxBackend().run(req)
        assert res.data == fake.stdout
        assert res.ext == 'mp3'

    @pytest.mark.blackbox_exempt('JWB: run_registered_subprocess is the subprocess transport boundary imported into the backend module; patching its module namespace is the only seam; assertions are on the returned MediaResult / rejection')
    def test_empty_stdout_raises(self):
        req = _prepared_chatterbox_req()
        empty = subprocess.CompletedProcess(args=['py', 'cli'], returncode=0,
                                           stdout=b'', stderr=b'')
        with patch('agent_cascade.tools.media_backends.chatterbox.run_registered_subprocess',
                   return_value=empty):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().run(req)
        msg = str(e.value)
        assert 'no audio on stdout' in msg

    @pytest.mark.blackbox_exempt('JWB: run_registered_subprocess is the subprocess transport boundary imported into the backend module; patching its module namespace is the only seam; assertions are on the returned MediaResult / rejection')
    def test_run_nonzero_returncode_raises(self):
        # run() must turn a non-zero exit into RuntimeError carrying the exit code
        # and a stderr excerpt (the CLI's documented failure contract).
        req = _prepared_chatterbox_req()
        fail = subprocess.CompletedProcess(args=['py', 'cli'], returncode=7,
                                          stdout=b'', stderr=b'boom')
        with patch('agent_cascade.tools.media_backends.chatterbox.run_registered_subprocess',
                   return_value=fail):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().run(req)
        msg = str(e.value)
        assert 'chatterbox TTS failed (exit 7)' in msg

    @pytest.mark.blackbox_exempt('JWB: run_registered_subprocess is the subprocess transport boundary imported into the backend module; patching its module namespace is the only seam; assertions are on the returned MediaResult / rejection')
    def test_run_timeout_raises(self):
        # run_registered_subprocess raising TimeoutExpired must surface as TimeoutError, not
        # leak the subprocess exception.
        req = _prepared_chatterbox_req()
        with patch('agent_cascade.tools.media_backends.chatterbox.run_registered_subprocess',
                   side_effect=subprocess.TimeoutExpired(cmd=['py', 'cli'], timeout=600)):
            with pytest.raises(TimeoutError) as e:
                ChatterboxBackend().run(req)
        msg = str(e.value)
        assert 'timed out' in msg

    @pytest.mark.blackbox_exempt('JWB: run_registered_subprocess is the subprocess transport boundary imported into the backend module; patching its module namespace is the only seam; assertions are on the returned MediaResult / rejection')
    def test_run_forwards_env_and_cwd(self):
        # The contract must actually reach run_registered_subprocess, not just sit in
        # ``prepared``: a kwargs-capturing fake proves what run() hands over.
        # Value checks live in the preflight test — here we only prove forwarding.
        req = _prepared_chatterbox_req()
        fake = subprocess.CompletedProcess(args=['py', 'cli'], returncode=0,
                                          stdout=b'\xff\xfb' + b'\x00' * 500,
                                          stderr=b'')
        with patch('agent_cascade.tools.media_backends.chatterbox.run_registered_subprocess',
                   side_effect=lambda *a, **kw: fake) as run_mock:
            res = ChatterboxBackend().run(req)
        assert res.data == fake.stdout
        args, kwargs = run_mock.call_args
        assert args[0] == req.prepared['argv']    # argv stays positional
        assert kwargs['cwd'] == _CHATTERBOX_REPO
        assert kwargs['env'] is req.prepared['env']  # the same dict, unmodified

    @pytest.mark.blackbox_exempt('JWB: run_registered_subprocess is the subprocess transport boundary imported into the backend module; patching its module namespace is the only seam; assertions are on the returned MediaResult / rejection')
    def test_run_without_contract_keys_still_inherits(self):
        # The .get() fallback: a hand-built/older prepared payload that omits the
        # contract keys must still run — run_registered_subprocess receives None for both,
        # which is its documented "inherit from the parent" behaviour.
        req = _prepared_chatterbox_req()
        req.prepared.pop('env')
        req.prepared.pop('cwd')
        fake = subprocess.CompletedProcess(args=['py', 'cli'], returncode=0,
                                          stdout=b'\xff\xfb' + b'\x00' * 500,
                                          stderr=b'')
        with patch('agent_cascade.tools.media_backends.chatterbox.run_registered_subprocess',
                   side_effect=lambda *a, **kw: fake) as run_mock:
            res = ChatterboxBackend().run(req)
        assert res.data == fake.stdout
        _, kwargs = run_mock.call_args
        assert kwargs['env'] is None and kwargs['cwd'] is None

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader and resolve_tool_path is the security seam; assertions are on observable req.prepared / rejection and the seam call')
    def test_unsupported_output_format_rejected(self, chatterbox_cfg):
        # A voice config naming an unsupported container must be rejected in preflight
        # (before any subprocess), not silently passed through to the CLI. A valid
        # reference_file is supplied so the ONLY way preflight raises is the format
        # check -- the test isolates that branch regardless of preflight ordering.
        cfg, py, cli, ref = chatterbox_cfg
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=str(ref))
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={'output_format': 'flac'}), \
              patch('agent_cascade.tools.media_backends.chatterbox.resolve_tool_path',
                    return_value=ref):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().preflight(req)
        msg = str(e.value)
        assert 'Unsupported output-format' in msg

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader and resolve_tool_path is the security seam; assertions are on observable req.prepared / rejection and the seam call')
    def test_format_override_aliases_to_ext(self, chatterbox_cfg):
        # BUG_0558: the cross-backend 'format' override must drive prepared['ext']
        # (and the CLI's --output-format) even though chatterbox historically only
        # knew the legacy 'output_format' key. A config baseline naming mp3 proves
        # the per-call 'format' wins.
        cfg, py, cli, ref = chatterbox_cfg
        for fmt in ('wav', 'mp3'):
            req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                              prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                              reference_file=str(ref), overrides={'format': fmt})
            with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                       return_value={'output_format': 'mp3'}), \
                  patch('agent_cascade.tools.media_backends.chatterbox.resolve_tool_path',
                        return_value=ref):
                ChatterboxBackend().preflight(req)
            assert req.prepared['ext'] == fmt
            # argv must encode the SAME container, else run() rejects the bytes.
            assert f'--output-format={fmt}' in req.prepared['argv']

    @pytest.mark.blackbox_exempt('JWB: _resolve_tts_config is a private voice-JSON loader and resolve_tool_path is the security seam; assertions are on observable req.prepared / rejection and the seam call')
    def test_format_override_rejects_unsupported(self, chatterbox_cfg):
        # An unsupported container handed to the 'format' alias is rejected in
        # preflight (before any subprocess), same contract as the legacy key.
        cfg, py, cli, ref = chatterbox_cfg
        req = MediaRequest(media_type='', backend_id='chatterbox', config_name=None,
                          prompt='x', negative_prompt='', config=cfg, agent_pool=None,
                          reference_file=str(ref), overrides={'format': 'flac'})
        with patch('agent_cascade.tools.media_backends.chatterbox._resolve_tts_config',
                   return_value={'output_format': 'mp3'}), \
              patch('agent_cascade.tools.media_backends.chatterbox.resolve_tool_path',
                    return_value=ref):
            with pytest.raises(RuntimeError) as e:
                ChatterboxBackend().preflight(req)
        msg = str(e.value)
        assert 'Unsupported output-format' in msg and 'flac' in msg


class TestMediaGenVRAM:
    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_vram_order_save_unload_run_restore(self, sdcpp_cfg):
        tool = MediaGen()
        order = []

        def _save(inst):
            order.append('save'); return True

        def _unload(base):
            order.append('unload'); return True

        def _restore(inst, held_endpoint_cfg=None):
            order.append('restore'); return True

        def _run(argv, **kwargs):
            order.append('run')
            out = argv[argv.index('-o') + 1]
            with open(out, 'wb') as f:
                f.write(b'png')
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b'', stderr=b'')

        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_run), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
              patch('agent_cascade.state_ops.restore_instance_state', side_effect=_restore):
            tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert order == ['save', 'unload', 'run', 'restore']

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_unload_raises_still_restores(self, sdcpp_cfg):
        # F1: the prologue is inside the try, so a raise from unload still restores.
        tool = MediaGen()

        def _unload(base):
            raise RuntimeError('unload blew up')

        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', return_value=True), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        m_restore.assert_called_once()
        assert 'ERROR' in result[0].text

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_save_state_fails_no_restore(self, sdcpp_cfg):
        # Save failure no longer aborts the release (user directive 2026-12-12:
        # toggle ON => ALWAYS unload; save is a bonus). The model still gets kicked
        # out; with nothing saved there is no KV to restore — the next LLM call
        # cold-reloads via autoloader JIT.
        tool = MediaGen()
        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', return_value=False), \
              patch('agent_cascade.state_ops.unload_all_models', return_value=True) as m_unload, \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert result[0].image == '/tmp/media/out.png'
        m_unload.assert_called_once()
        m_restore.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: _state_label is seeded on the fake instance by the save side-effect mirroring production (no public setter, Q1); assertions are on observable save/unload/restore order via state_ops boundary mocks')
    def test_not_capable_still_unloads(self, sdcpp_cfg):
        # An endpoint WITHOUT state-save capability must not skip the release:
        # save is skipped, the model is still unloaded, and no restore is attempted
        # (nothing was saved — JIT cold reload on the next call covers it).
        tool = MediaGen()
        inst = MagicMock()
        inst._last_endpoint_config = {
            'state_save_enabled': False,
            'api_base': 'http://localhost:1234',
            'model': 'test-model',
        }
        inst._state_label = None
        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state') as m_save, \
              patch('agent_cascade.state_ops.unload_all_models', return_value=True) as m_unload, \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert result[0].image == '/tmp/media/out.png'
        m_save.assert_not_called()
        m_unload.assert_called_once()
        m_restore.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_media_save_failure_still_restores(self, sdcpp_cfg):
        tool = MediaGen()
        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media',
                    side_effect=RuntimeError('disk full')), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', return_value=True), \
              patch('agent_cascade.state_ops.unload_all_models', return_value=True), \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        m_restore.assert_called_once()
        assert 'ERROR' in result[0].text

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_preflight_failure_touches_zero_vram(self, sdcpp_cfg):
        # V1: a config/model failure in preflight must NOT save/unload/restore.
        tool = MediaGen()
        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config',
                    side_effect=RuntimeError('model file missing')), \
              patch('agent_cascade.state_ops.save_instance_state') as m_save, \
              patch('agent_cascade.state_ops.unload_all_models') as m_unload, \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        m_save.assert_not_called()
        m_unload.assert_not_called()
        m_restore.assert_not_called()
        assert 'ERROR' in result[0].text

    # ── Parallel media_gen batch deferral (mirror of the call_agent KV optimization) ──
    # N media_gen calls in one turn share ONE instance. Only the FIRST may do the save/unload prologue
    # (the model is already free after it); only the LAST may do the KV restore (via the _state_label the
    # first call armed). These tests assert the EFFECT (exactly one save, exactly one restore), not the
    # plumbing, and a single-call control proving the guard is inert when first==last.

    @pytest.mark.parametrize('calls, expected_order', [
        # Control: single call, default flags (first==last) → save → unload → restore via the held endpoint.
        # Proves the batch guard is inert for the working single case.
        ([(True, True)], ['save', 'unload', 'restore']),
        # Batch of 2 sharing one instance: call 1 (first, not last) saves+unloads and DEFERS the restore;
        # call 2 (not first, last) skips the prologue and restores via the pending _state_label. Net: one
        # save, one unload, one restore across the whole batch.
        ([(True, False), (False, True)], ['save', 'unload', 'restore']),
        # A lone non-last call must NOT restore (the last call / safety net owns it) — but the deferred
        # marker MUST survive the skipped restore so the eventual owner can find it.
        ([(True, False)], ['save', 'unload']),
    ])
    @pytest.mark.blackbox_exempt('JWB: _state_label has no public accessor (Q1); assertions are on observable save/unload/restore order via state_ops boundary mocks, plus the deferred-marker survival assert')
    def test_batch_deferral_restore_effect(self, sdcpp_cfg, calls, expected_order):
        # Assert the EFFECT (save/unload/restore counts across the batch), not the plumbing. For any batch
        # that ends WITHOUT a restore, additionally assert the deferred _state_label survives — this is the
        # marker the last call or the dispatch-loop safety net consumes; if it were cleared by a skipped
        # call, the deferred restore would silently no-op and the caller would cold-reload.
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        inst._state_label = None
        order = []

        def _save(i, set_label=True):
            order.append('save'); i._state_label = 'test-model'; return True

        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=lambda b: order.append('unload') or True), \
              patch('agent_cascade.state_ops.restore_held_slot_state', side_effect=lambda *a, **k: order.append('restore')):
            for is_first_vram, is_last_vram in calls:
                tool.call({'prompt': 'a cube', 'backend': 'sdcpp'},
                          is_first_vram=is_first_vram, is_last_vram=is_last_vram, agent_instance_name='inst')

        assert order == expected_order
        if 'restore' not in expected_order:
            assert inst._state_label == 'test-model'  # deferred marker survives the skipped restore


# ── BUG_0625: dispatcher maps a mid-render cancel to a cancelled result ───────

class TestMediaGenCancellation:
    @pytest.mark.blackbox_exempt('JWB: _restore_if_needed is a private MediaGen method with no public observer for the restore firing; assertions are on the observable cancelled result text')
    def test_run_item_cancelled_maps_to_cancelled_result(self):
        # backend.run raising MediaGenCancelled must return the distinct NON-"failed"
        # cancelled string AND still fire the mandatory VRAM restore (identical to the
        # error path). Driven directly through _run_item with is_first_vram=False so
        # the save/unload prologue is skipped (only the generate→except path matters).
        tool = MediaGen()
        backend = MagicMock()
        backend.run.side_effect = MediaGenCancelled('tool-terminate requested')
        req = _req(backend_id='comfyui')  # prepared is None → finally unlink no-ops
        with patch.object(tool, '_restore_if_needed') as m_restore:
            items = tool._run_item(
                backend, req, _fake_instance(),
                is_first_vram=False, is_last_vram=True,
            )
        m_restore.assert_called_once()
        assert 'ERROR: Media generation failed' not in items[0].text
        assert 'cancelled' in items[0].text.lower()


# ── BUG_0554: caption-before-restore handoff (tool side) ──────────────────────

class TestMediaGenCaptionDeferral:
    """_restore_if_needed(defer_for_caption=...) hands the pending restore to the router's
    mailbox when the caption pass will actually caption; every other case restores now."""

    @staticmethod
    def _run_one(tool, inst, pool, cfg, fire=None):
        """Drive one successful sdcpp image call with a warranted router; return log + mailbox.

        ``fire`` (optional) runs INSIDE the patch context right after tool.call — needed to
        fire a mailbox entry while the restore side-effect is still patched.
        """
        order = []
        mailbox = {}

        def _save(i, set_label=True):
            order.append('save'); i._state_label = 'test-model'; return True

        router = pool.api_router
        router.caption_restore_deferral_warranted.return_value = True
        router.register_deferred_vram_restore.side_effect = lambda name, fn: mailbox.__setitem__(name, fn)
        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=lambda b: order.append('unload') or True), \
              patch('agent_cascade.state_ops.restore_held_slot_state',
                    side_effect=lambda *a, **k: order.append('restore')):
            tool.call({'prompt': 'a cube', 'backend': 'sdcpp'}, agent_instance_name='inst')
            if fire is not None:
                fire(mailbox, order)
        return order, mailbox, router

    @pytest.mark.blackbox_exempt('JWB: _state_label is seeded on the fake instance by the save side-effect mirroring production (no public setter, Q1); assertions are on observable save/unload/restore order via state_ops boundary mocks')
    def test_warranted_defers_restore_and_mailbox_fires_it(self, sdcpp_cfg):
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        inst.instance_name = 'inst1'
        inst.agent_class = 'Generalist'  # mixed casing on purpose: F8 pin below
        inst._state_label = None

        pre = {}

        def _fire_box(m, o):
            # Capture the DEFERRED state BEFORE firing — this is what distinguishes
            # deferred-then-fired from restored-immediately (the unwarranted control).
            pre['order'] = list(o)
            pre['mailbox'] = list(m)
            m['inst1']()

        order, mailbox, router = self._run_one(tool, inst, tool.agent_pool, sdcpp_cfg,
                                               fire=_fire_box)

        assert pre['order'] == ['save', 'unload'], \
            'warranted caption pass must NOT restore immediately'
        assert pre['mailbox'] == ['inst1'], \
            'the pending restore must be handed to the router mailbox before firing'
        assert order == ['save', 'unload', 'restore'], \
            'firing the mailbox must perform the restore'
        # F8 pin: media_gen must pass the SAME lowercased agent_class as llm_call's
        # caption gate, or a casing-sensitive checker splits warrant from gate.
        router.caption_restore_deferral_warranted.assert_called_once_with(
            'inst1', 'image', agent_type='generalist')

    @pytest.mark.blackbox_exempt('JWB: _state_label is seeded on the fake instance by the save side-effect mirroring production (no public setter, Q1); assertions are on observable save/unload/restore order via state_ops boundary mocks')
    def test_unwarranted_restores_immediately(self, sdcpp_cfg):
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        inst.instance_name = 'inst1'
        inst.agent_class = 'generalist'
        inst._state_label = None
        order = []

        def _save(i, set_label=True):
            order.append('save'); i._state_label = 'test-model'; return True

        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=lambda b: order.append('unload') or True), \
              patch('agent_cascade.state_ops.restore_held_slot_state',
                    side_effect=lambda *a, **k: order.append('restore')):
            tool.agent_pool.api_router.caption_restore_deferral_warranted.return_value = False
            tool.call({'prompt': 'a cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert order == ['save', 'unload', 'restore'], 'caption off => restore timing unchanged'
        tool.agent_pool.api_router.register_deferred_vram_restore.assert_not_called()

    @pytest.mark.blackbox_exempt('JWB: _state_label is seeded on the fake instance by the save side-effect mirroring production (no public setter, Q1); assertions are on observable save/unload/restore order via state_ops boundary mocks')
    def test_router_error_restores_immediately(self, sdcpp_cfg):
        tool = MediaGen()
        tool.agent_pool = MagicMock()
        inst = _fake_instance()
        inst.instance_name = 'inst1'
        inst.agent_class = 'generalist'
        inst._state_label = None
        order = []

        def _save(i, set_label=True):
            order.append('save'); i._state_label = 'test-model'; return True

        tool.agent_pool.api_router.caption_restore_deferral_warranted.side_effect = RuntimeError('router gone')
        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=lambda b: order.append('unload') or True), \
              patch('agent_cascade.state_ops.restore_held_slot_state',
                    side_effect=lambda *a, **k: order.append('restore')):
            tool.call({'prompt': 'a cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert order == ['save', 'unload', 'restore'], 'a router failure must not strand the restore'


# ── release_model_around_call opt-out (W2 / T5-T7) ────────────────────────────

class TestReleaseModelFlag:
    """Per-backend VRAM opt-out. Absent + manifest default True == today's dance
    (pinned by TestMediaGenVRAM.test_vram_order); explicit false => zero calls."""

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_flag_false_zero_vram_calls(self, sdcpp_cfg):
        cfg = {k: dict(v) if isinstance(v, dict) else v for k, v in sdcpp_cfg.items()}
        cfg['sdcpp'] = dict(cfg['sdcpp'])
        cfg['sdcpp']['release_model_around_call'] = False
        tool = MediaGen()
        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.save_instance_state') as m_save, \
              patch('agent_cascade.state_ops.unload_all_models') as m_unload, \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')
        m_save.assert_not_called()
        m_unload.assert_not_called()
        m_restore.assert_not_called()
        assert result[0].image == '/tmp/media/out.png'

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_flag_true_explicit_full_dance(self, sdcpp_cfg):
        cfg = {k: dict(v) if isinstance(v, dict) else v for k, v in sdcpp_cfg.items()}
        cfg['sdcpp'] = dict(cfg['sdcpp'])
        cfg['sdcpp']['release_model_around_call'] = True
        tool = MediaGen()
        order = []

        def _save(inst):
            order.append('save'); return True

        def _unload(base):
            order.append('unload'); return True

        def _restore(inst, held_endpoint_cfg=None):
            order.append('restore'); return True

        def _run(argv, **kwargs):
            order.append('run')
            out = argv[argv.index('-o') + 1]
            with open(out, 'wb') as f:
                f.write(b'png')
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b'', stderr=b'')

        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_run), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
              patch('agent_cascade.state_ops.restore_instance_state', side_effect=_restore):
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')
        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].image == '/tmp/media/out.png'

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_flag_is_per_block_not_global(self, sdcpp_cfg):
        """A neighbour block's false must not disable the caller's dance (T7)."""
        cfg = {k: dict(v) if isinstance(v, dict) else v for k, v in sdcpp_cfg.items()}
        cfg['chatterbox'] = dict(cfg['chatterbox'])
        cfg['chatterbox']['release_model_around_call'] = False
        tool = MediaGen()
        order = []

        def _save2(inst):
            order.append('save'); return True

        def _unload2(base):
            order.append('unload'); return True

        def _restore2(inst, held_endpoint_cfg=None):
            order.append('restore'); return True

        def _run2(argv, **kwargs):
            order.append('run')
            out = argv[argv.index('-o') + 1]
            with open(out, 'wb') as f:
                f.write(b'png')
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b'', stderr=b'')

        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_run2), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.is_autoloader_endpoint', return_value=True), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save2), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload2), \
              patch('agent_cascade.state_ops.restore_instance_state', side_effect=_restore2):
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')
        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].image == '/tmp/media/out.png'

    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_pool_present_restore_uses_held_slot_helper(self, sdcpp_cfg):
        """F4: production path — with a live pool the restore MUST route through
        restore_held_slot_state(pool, instance, name, label=name), NOT the
        pool-None fallback. The held endpoint is resolved LIVE from the pool
        router (the carried 'held' dict is the SAVED endpoint and may be stale);
        the stable instance-name label survives a system agent consuming
        _state_label inside the window. Patching the helper (not HTTP) proves
        routing + arguments; the helper's own request behaviour is state_ops'
        contract, tested there."""
        tool = MediaGen(agent_pool=MagicMock(name='agent_pool'))
        inst = _fake_instance()
        inst.instance_name = 'caller_agent'
        inst.kv_birth_ts = '20260101_000000'
        order = []

        def _save(inst_):
            order.append('save'); return True

        def _unload(base):
            order.append('unload'); return True

        def _restore_held(pool, inst_, inst_name, label=None):
            order.append('restore')
            # The real helper resolves the held endpoint from pool.api_router;
            # assert it received the pool and the stable label, not a stale cfg.
            assert label == f'caller_agent_{inst.kv_birth_ts}' and inst_name == 'caller_agent'
            return True

        def _run(argv, **kwargs):
            order.append('run')
            out = argv[argv.index('-o') + 1]
            with open(out, 'wb') as f:
                f.write(b'png')
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=b'', stderr=b'')

        held_restore = MagicMock(name='restore_held_slot_state')
        held_restore.side_effect = _restore_held
        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_run), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'), \
              patch('agent_cascade.state_ops.save_instance_state', side_effect=_save), \
              patch('agent_cascade.state_ops.unload_all_models', side_effect=_unload), \
              patch('agent_cascade.state_ops.restore_held_slot_state', side_effect=held_restore), \
              patch('agent_cascade.state_ops.restore_instance_state') as fallback_restore:
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert order == ['save', 'unload', 'run', 'restore']
        assert result[0].image == '/tmp/media/out.png'
        held_restore.assert_called_once()
        args, kwargs = held_restore.call_args
        assert args[0] is not None                      # the pool is threaded through
        assert args[2] == 'caller_agent'
        assert kwargs.get('label') == f'caller_agent_{inst.kv_birth_ts}'  # stable stamped label, not _state_label
        fallback_restore.assert_not_called()            # production path, not the fallback


# ── DMS bound declaration (plan t292 — single dispatch-boundary writer) ────────
# media_gen no longer writes _in_blocking_tool itself; the boundary (ToolDispatcher)
# is the single writer. media_gen's contribution is dms_bound(): the resolved backend
# timeout the boundary carries. The set/clear behaviour is covered generically by
# tests/test_holder_dms.py::TestDispatchBoundary.

class TestMediaGenDmsBound:
    def test_dms_bound_returns_resolved_backend_timeout(self, sdcpp_cfg):
        """t292: MediaGen.dms_bound() returns the resolved backend timeout (the value the
        boundary carries). For sdcpp the resolved timeout is 900.0 — the same value the old
        scattered marker carried, now exposed as the tool's declared bound."""
        tool = MediaGen()
        inst = MagicMock()
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg):
            bound = tool.dms_bound({'prompt': 'a red cube', 'backend': 'sdcpp'}, inst)
        assert bound == 900.0, f"dms_bound must return the resolved sdcpp timeout, got {bound!r}"

    def test_dms_bound_parses_json_string_args(self, sdcpp_cfg):
        """dms_bound accepts the raw JSON-string tool args the boundary may pass through."""
        tool = MediaGen()
        inst = MagicMock()
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg):
            bound = tool.dms_bound('{"backend": "sdcpp"}', inst)
        assert bound == 900.0, f"dms_bound must parse JSON-string args, got {bound!r}"

    def test_dms_bound_kobold_tts_carries_teardown_headroom(self):
        """kobold_tts teardown (process-tree-exit wait) runs AFTER generation, OUTSIDE the
        generation budget, so the DMS wall-clock bound must carry that extra headroom — otherwise
        a healthy-but-slow run is killed mid-teardown and VRAM restore is skipped (leak).

        The bound = configured timeout + TEARDOWN_HEADROOM, and it MUST be strictly LARGER than
        preflight's internal generation budget (the bare configured timeout). They are different
        quantities; asserting they're equal would be the bug."""
        import agent_cascade.tools.media_backends.kobold_tts as kmod
        cfg = {
            'kobold_tts': {
                'binary': r'C:\bin\koboldcpp.exe', 'models_dir': r'C:\models',
                'config_dir': r'C:\configs\tts', 'default_config': 'kokoro_default',
                'timeout': 200, 'ready_timeout': 120, 'port_range': [5100, 5199],
                'media_types': {'audio': ['kokoro_default']},
            },
        }
        tool = MediaGen()
        inst = MagicMock()
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            bound = tool.dms_bound({'backend': 'kobold_tts'}, inst)
        gen_budget = 200  # preflight's internal generation budget = configured timeout
        # DMS bound carries the headroom on top of the generation budget.
        assert bound == gen_budget + kmod.TEARDOWN_HEADROOM, \
            f"dms_bound must be gen-budget + teardown headroom for kobold_tts, got {bound!r}"
        # The two budgets are DISTINCT: DMS bound strictly exceeds the generation budget.
        assert bound > gen_budget
        assert bound == kmod.kobold_tts_dms_bound(cfg, cfg['kobold_tts'])

    @pytest.mark.blackbox_exempt('JWB: _in_blocking_tool is a Q1 marker with no public accessor and _sdcpp_generate is a private image_gen helper; assertions are on the observable call() result and the untouched sentinel')
    def test_call_does_not_write_marker_boundary_owns_it(self, sdcpp_cfg):
        """t292: media_gen.call() no longer writes _in_blocking_tool — the dispatch boundary
        is the single writer. A plain (non-MagicMock) instance proves call() leaves the marker
        untouched across the whole generation path."""
        class _PlainInst:
            _in_blocking_tool = 'SENTINEL'
        inst = _PlainInst()
        tool = MediaGen()

        def _gen(argv, timeout=None):
            # During generation the marker must still be the untouched sentinel.
            assert inst._in_blocking_tool == 'SENTINEL', 'call() wrote the marker — boundary must own it'
            out = argv[argv.index('-o') + 1]
            with open(out, 'wb') as f:
                f.write(b'png')
            return b'\x89PNG-fake'

        _wire_instance(tool, inst)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config',
                    return_value=_resolved_config()), \
              patch('agent_cascade.tools.media_backends.sdcpp._sdcpp_generate', side_effect=_gen), \
              patch('agent_cascade.tools.media_gen.save_media_to_media',
                    return_value='/tmp/media/out.png'):
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert result[0].image == '/tmp/media/out.png'
        assert inst._in_blocking_tool == 'SENTINEL', 'call() must not mutate the marker'

    def test_dms_bound_comfyui_autolaunch_adds_launch_window(self):
        """AC9: with ComfyUI auto-launch ON, the DMS bound must cover the cold-boot
        launch window IN ADDITION to the render budget, because the holder marker is
        stamped at dispatch, before preflight ever launches the server. Launch is one
        cold boot per batch, so the launch window is added FLAT (not per render)."""
        cfg = {'comfyui': {
            'url': 'http://127.0.0.1:8188', 'workflow_dir': r'C:\wf',
            'default_workflow': 'flux', 'timeout': 900,
            'auto_launch': True, 'launch_command': r'N:\comfy\run_nvidia_gpu.bat',
            'launch_timeout': 600,
        }}
        tool = MediaGen()
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            bound = tool.dms_bound({'prompt': 'a', 'backend': 'comfyui'}, MagicMock())
        # 900 render budget + 600 launch window = 1500, and it must be at least that.
        assert bound >= 1500.0, f"auto_launch bound must cover boot, got {bound!r}"
        assert bound == 900.0 + 600.0

    def test_dms_bound_comfyui_autolaunch_off_is_unchanged(self):
        """AC9 regression (other arm): with auto_launch absent/False, dms_bound must
        equal today's plain resolved-timeout value EXACTLY — no launch window added.
        Guards against ever stamping a boot window when the server is always-on."""
        cfg_off = {'comfyui': {'url': 'http://127.0.0.1:8188', 'timeout': 900}}
        cfg_false = {'comfyui': {'url': 'http://127.0.0.1:8188', 'timeout': 900,
                                 'auto_launch': True, 'launch_command': '   '}}
        tool = MediaGen()
        for cfg in (cfg_off, cfg_false):
            with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
                bound = tool.dms_bound({'prompt': 'a', 'backend': 'comfyui'}, MagicMock())
            assert bound == 900.0, f"autolaunch-off bound must be plain timeout, got {bound!r}"


# ── reference_file security seam (resolve BEFORE upload/subprocess) ───────────

class TestReferenceFileSecurity:
    @pytest.mark.blackbox_exempt('JWB: comfyui preflight helpers _load_workflow/_inject_params/_inject_sampler_params are private graph seams; assertions are on observable ERROR result and zero VRAM calls via state_ops boundary mocks')
    def test_out_of_roots_reference_file_errors_before_vram(self):
        # An out-of-roots reference_file must be rejected in preflight (resolve_tool_path
        # raises ValueError) with ZERO VRAM touched.
        tool = MediaGen()
        _wire_instance(tool, _fake_instance())
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=_mg_cfg()), \
              patch('agent_cascade.tools.media_backends.comfyui.resolve_tool_path',
                    side_effect=ValueError('outside allowed roots')), \
              patch('agent_cascade.tools.media_backends.comfyui._load_workflow', return_value={}), \
              patch('agent_cascade.tools.media_backends.comfyui._inject_params',
                    return_value=({}, [])), \
              patch('agent_cascade.tools.media_backends.comfyui._inject_sampler_params',
                    return_value=({}, [])), \
              patch('agent_cascade.state_ops.save_instance_state') as m_save, \
              patch('agent_cascade.state_ops.unload_all_models') as m_unload, \
              patch('agent_cascade.state_ops.restore_instance_state') as m_restore:
            result = tool.call({'prompt': 'edit this', 'backend': 'comfyui',
                                'reference_file': r'C:\outside\escape.png'}, agent_instance_name='inst')

        m_save.assert_not_called()
        m_unload.assert_not_called()
        m_restore.assert_not_called()
        assert 'ERROR' in result[0].text

    @pytest.mark.blackbox_exempt('JWB: comfyui preflight helpers _load_workflow/_inject_params/_inject_sampler_params/_upload_image are private graph seams with no public injection point; assertions are on observable req.prepared and the resolve_tool_path security-seam call')
    def test_reference_file_resolved_via_ro_mode(self):
        # preflight must call resolve_tool_path with mode='ro' and the agent pool,
        # BEFORE any upload.
        req = _req(backend_id='comfyui', reference_file=r'C:\inside\ref.png')
        req.agent_pool = MagicMock()
        resolved = MagicMock()
        resolved.is_file.return_value = True
        with patch('agent_cascade.tools.media_backends.comfyui.resolve_tool_path',
                   return_value=resolved) as m_resolve, \
             patch('agent_cascade.tools.media_backends.comfyui._load_workflow',
                   return_value={'1': {'class_type': 'LoadImage', 'inputs': {'image': 'x.png'}}}), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_params',
                   return_value=({'1': {'class_type': 'LoadImage', 'inputs': {'image': 'x.png'}}}, [])), \
             patch('agent_cascade.tools.media_backends.comfyui._inject_sampler_params',
                   return_value=({}, [])), \
             patch('agent_cascade.tools.media_backends.comfyui._upload_image',
                   return_value='uploaded_ref'):
            ComfyUIBackend().preflight(req)
        m_resolve.assert_called_once()
        # mode='ro' and agent_pool passed through:
        _, kwargs = m_resolve.call_args
        assert kwargs.get('mode') == 'ro'
        assert 'agent_pool' in kwargs
        # The LoadImage node was rewired to the uploaded reference:
        assert req.prepared['workflow']['1']['inputs']['image'] == 'uploaded_ref'


# ── ComfyUI output extraction byte-identical to image_gen ────────────────────

class TestComfyUIByteIdentity:
    @pytest.mark.blackbox_exempt('JWB: _comfyui_generate is a private ComfyUI transport with no public injection point; assertions are on byte-identical MediaResult data/meta')
    def test_run_delegates_to_image_gen_comfyui_generate(self):
        # The backend's run() must return EXACTLY what image_gen._comfyui_generate
        # returns for the same inputs — no re-encoding, no transformation.
        url = 'http://127.0.0.1:8188'
        workflow = {'1': {'class_type': 'KSampler'}}
        fixed = (b'\x89PNG-real-bytes', {'seed': 42})

        req = _req(backend_id='comfyui')
        req.prepared = {'url': url, 'workflow': workflow, 'timeout': 180}
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate',
                   return_value=fixed):
            res = ComfyUIBackend().run(req)
        assert res.data == fixed[0]
        assert res.meta == fixed[1]

        # Same call through the real image_gen function yields identical bytes.
        # Reference the module attribute (not a direct symbol) so the patch intercepts.
        import agent_cascade.tools.image_gen as _ig
        with patch('agent_cascade.tools.image_gen._comfyui_generate', return_value=fixed):
            direct = _ig._comfyui_generate(url, workflow, timeout=180)
        assert direct[0] == res.data


# ── BUG_0626: cooperative cancel on the ComfyUI IMAGE route (run → _comfyui_generate) ──

class TestComfyUIBackendImageCancelHook:
    """BUG_0626: run()'s IMAGE branch threads the same peek-based cancel_check built
    for video/music into _comfyui_generate, so an image render cooperates with
    terminate/stop. `is True` guards keep a MagicMock pool inert."""

    def _req(self):
        req = MediaRequest(backend_id='comfyui')
        # No 'fetch' key → run() takes the IMAGE branch (_comfyui_generate).
        req.prepared = {'url': 'http://x', 'workflow': {}, 'timeout': 10}
        req.agent_instance_name = 'instX'
        return req

    @pytest.mark.blackbox_exempt('JWB: _comfyui_generate is a private ComfyUI transport with no public injection point; assertions are on the returned MediaResult / cancel_check behaviour')
    def test_run_image_wires_cancel_check_true_for_terminated_pool(self):
        req = self._req()
        pool = MagicMock()
        pool.has_terminate_tools_requested.return_value = True
        req.agent_pool = pool
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate',
                   return_value=(b'x', {'seed': 1})) as m, \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            res = ComfyUIBackend().run(req)
        assert res.ext == 'png'
        passed = m.call_args.kwargs.get('cancel_check')
        assert passed is not None and passed() is True

    @pytest.mark.blackbox_exempt('JWB: _comfyui_generate is a private ComfyUI transport with no public injection point; assertions are on the returned MediaResult / cancel_check behaviour')
    def test_run_image_wires_cancel_check_true_for_stopped_pool(self):
        # Fix parity with video: no terminate signal but pool.stopped → cancel_check True.
        req = self._req()
        req.agent_instance_name = None
        pool = MagicMock()
        pool.stopped = True
        req.agent_pool = pool
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate',
                   return_value=(b'x', {'seed': 1})) as m, \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            ComfyUIBackend().run(req)
        passed = m.call_args.kwargs.get('cancel_check')
        assert passed is not None and passed() is True

    @pytest.mark.blackbox_exempt('JWB: _comfyui_generate is a private ComfyUI transport with no public injection point; assertions are on the returned MediaResult / cancel_check behaviour')
    def test_run_image_mock_pool_does_not_self_cancel(self):
        # A MagicMock pool's auto-fabricated attrs are never `is True` → cancel_check()
        # False → render runs normally. Inertness guard.
        req = self._req()
        req.agent_pool = MagicMock()
        with patch('agent_cascade.tools.media_backends.comfyui._comfyui_generate',
                   return_value=(b'x', {'seed': 1})) as m, \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            res = ComfyUIBackend().run(req)
        assert res.ext == 'png'
        passed = m.call_args.kwargs.get('cancel_check')
        assert passed is not None and passed() is False

    @pytest.mark.blackbox_exempt('JWB: comfyui_server activity_start/activity_end are private server-lifecycle seams; assertions are on the observable MediaGenCancelled raise')
    def test_run_image_stopped_pool_raises_end_to_end(self):
        # Step 1 + Step 2 wired through the REAL _comfyui_generate: a stopped pool
        # cancels at the pre-submit gate (before any client/job), so the render raises
        # MediaGenCancelled instead of spinning to the 900s timeout. No network: the
        # unreachable url is never contacted because we bail before the /prompt POST.
        req = MediaRequest(backend_id='comfyui')
        req.prepared = {'url': 'http://127.0.0.1:1', 'workflow': {}, 'timeout': 900}
        req.agent_instance_name = None
        pool = MagicMock()
        pool.stopped = True
        req.agent_pool = pool
        with patch('agent_cascade.tools.media_backends.comfyui_server.activity_start'), \
             patch('agent_cascade.tools.media_backends.comfyui_server.activity_end'):
            with pytest.raises(MediaGenCancelled):
                ComfyUIBackend().run(req)


# ── feedback / caption contract ──────────────────────────────────────────────

class TestFeedbackContract:
    @pytest.mark.blackbox_exempt('JWB: _resolve_sdcpp_config is a private image_gen helper with no public injection point (reads config_dir JSON); assertions are on the observable call() result / VRAM order via state_ops boundary mocks')
    def test_image_feedback_format(self, sdcpp_cfg):
        tool = MediaGen()
        _wire_instance(tool, None)
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=sdcpp_cfg), \
              patch('agent_cascade.tools.media_backends.sdcpp._resolve_sdcpp_config', return_value=_resolved_config()), \
              patch('subprocess.run', side_effect=_fake_run_write_bytes()), \
              patch('agent_cascade.tools.media_gen.save_media_to_media', return_value='/tmp/media/out.png'):
            result = tool.call({'prompt': 'a red cube', 'backend': 'sdcpp'}, agent_instance_name='inst')

        assert len(result) == 2
        assert result[0].image == '/tmp/media/out.png'
        assert not result[0].caption  # image left uncaptioned (router auto-captions)
        assert 'backend=sdcpp' in result[1].text
        assert 'config=z_image_turbo' in result[1].text

    def test_audio_content_item_uses_audio_field(self):
        # TTS/music are audio → ContentItem(audio=...), never a 'tts'/'music' field.
        item = MediaGen._typed_content_item.__wrapped__ if False else None
        tool = MediaGen()
        ci = tool._typed_content_item('audio', '/tmp/media/a.mp3')
        assert ci.audio == '/tmp/media/a.mp3'
        assert ci.image is None and ci.video is None

    def test_elapsed_format_in_feedback(self):
        assert _fmt_elapsed(12.345) == '12.3s'

    def test_audio_feedback_includes_voice_when_reference_present(self):
        # The auto-supplied/explicit voice identity (prepared['reference']) must
        # surface in the audio feedback line (the "missing voice feedback" fix).
        tool = MediaGen()
        help_text = tool._build_feedback(
            'audio', '/tmp/media/a.mp3', 'chatterbox',
            {'config_name': 'chatterbox_default', 'reference': 'af_Bella.wav'},
            1.23,
        )
        assert 'Generated audio:' in help_text
        assert 'backend=chatterbox' in help_text
        assert 'voice=af_Bella.wav' in help_text
        assert 'config=chatterbox_default' in help_text

    def test_audio_feedback_omits_voice_when_no_reference(self):
        # A backend without a 'reference' key (e.g. kobold_tts) must NOT emit a
        # 'voice=' fragment, and a None prepared must not raise (the guard).
        tool = MediaGen()
        help_text = tool._build_feedback(
            'audio', '/tmp/media/a.wav', 'kobold_tts',
            {'config_name': 'kokoro_default'}, 1.0,
        )
        assert 'voice=' not in help_text
        assert 'backend=kobold_tts' in help_text
        none_text = tool._build_feedback('audio', '/x/a.wav', 'b', None, 1.0)
        assert 'Generated audio:' in none_text


# ── comfyui media-type inference (no caller media_type param) ─────────────────

class TestMediaInference:
    """comfyui derives media_type from the loaded workflow: YuE2→audio, video save node→video, else image."""
    def test_infer_music(self):
        wf = {'22': {'class_type': 'YuE2GenerateMusic', 'inputs': {}},
              '10': {'class_type': 'SaveAudioAdvanced', 'inputs': {}}}
        assert _infer_media_type(wf) == 'audio'

    def test_infer_video(self):
        wf = {'1': {'class_type': 'KSampler', 'inputs': {}},
              '9': {'class_type': 'SaveVideo', 'inputs': {}}}
        assert _infer_media_type(wf) == 'video'

    def test_infer_video_vhs(self):
        # VideoHelperSuite graphs combine via VHS_VideoCombine, not SaveVideo.
        wf = {'1': {'class_type': 'KSampler', 'inputs': {}},
              '145': {'class_type': 'VHS_VideoCombine', 'inputs': {}}}
        assert _infer_media_type(wf) == 'video'

    def test_infer_image(self):
        wf = {'1': {'class_type': 'KSampler', 'inputs': {}},
              '9': {'class_type': 'SaveImage', 'inputs': {}}}
        assert _infer_media_type(wf) == 'image'

    def test_music_wins_over_video(self):
        # A YuE2 graph also has a SaveAudio node; music must be detected FIRST.
        wf = {'22': {'class_type': 'YuE2GenerateMusic', 'inputs': {}},
              '9': {'class_type': 'SaveVideo', 'inputs': {}}}
        assert _infer_media_type(wf) == 'audio'


# ── __help self-documentation ────────────────────────────────────────────────

class TestHelpCommand:
    def test_help_returns_text_without_generating(self):
        cfg = {'comfyui': {'workflow_dir': 'x', 'media_types': {'image': ['a'], 'audio': ['yue2_full']}}}
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            result = MediaGen().call({'prompt': '__help'})
        assert len(result) == 1
        assert result[0].image is None and result[0].audio is None and result[0].video is None
        assert 'backend: comfyui' in result[0].text
        assert 'yue2_full' in result[0].text

    # ── BUG_0581: per-workflow sidecar usage overrides the manifest tail ──────

    def test_help_usage_prefers_sidecar_field(self, tmp_path):
        """A sidecar 'usage' field is the workflow's own knob documentation."""
        (tmp_path / 'wf1.json').write_text(json.dumps(
            {'1': {'class_type': 'KSampler', 'inputs': {}},
             '2': {'class_type': 'VHS_VideoCombine', 'inputs': {}}}), encoding='utf-8')
        (tmp_path / 'wf1.meta.json').write_text(json.dumps(
            {'description': 'desc', 'usage': 'prompt="x", media_size={"duration": 8}'}), encoding='utf-8')
        cfg = {'comfyui': {'workflow_dir': str(tmp_path),
                           'media_types': {'video': ['wf1'], 'image': [], 'audio': []}}}
        help_text = MediaGen()._format_media_help(cfg, 'comfyui')
        assert 'usage: backend=comfyui, config=wf1,' in help_text
        assert 'prompt="x"' in help_text
        assert 'media_size={"duration": 8}' in help_text

    def test_help_usage_falls_back_without_sidecar(self, tmp_path):
        """No sidecar usage field → manifest usage_hints tail unchanged."""
        (tmp_path / 'wf1.json').write_text(json.dumps(
            {'1': {'class_type': 'KSampler', 'inputs': {}},
             '2': {'class_type': 'VHS_VideoCombine', 'inputs': {}}}), encoding='utf-8')
        cfg = {'comfyui': {'workflow_dir': str(tmp_path),
                           'media_types': {'video': ['wf1'], 'image': [], 'audio': []}}}
        help_text = MediaGen()._format_media_help(cfg, 'comfyui')
        assert 'usage: backend=comfyui, config=wf1,' in help_text
        assert 'media_size' not in help_text.split('config=wf1,')[1].splitlines()[0]

    # ── BUG_0583: unclaimed workflows group by graph-inferred media type ──────

    def test_help_groups_unclaimed_workflow_by_inferred_type(self, tmp_path):
        """Drop-in workflow needs no claim: listed under its inferred type, no marker."""
        (tmp_path / 'vhs.json').write_text(json.dumps(
            {'1': {'class_type': 'KSampler', 'inputs': {}},
             '2': {'class_type': 'VHS_VideoCombine', 'inputs': {}}}), encoding='utf-8')
        cfg = {'comfyui': {'workflow_dir': str(tmp_path),
                           'media_types': {'video': [], 'image': [], 'audio': []}}}
        help_text = MediaGen()._format_media_help(cfg, 'comfyui')
        assert '- vhs' in help_text
        assert '(unclaimed)' not in help_text

    def test_help_unreadable_workflow_keeps_unclaimed_marker(self, tmp_path):
        """Inference failure (unparsable JSON) falls back to marker + first type, never raises."""
        (tmp_path / 'broken.json').write_text('{not json', encoding='utf-8')
        cfg = {'comfyui': {'workflow_dir': str(tmp_path),
                           'media_types': {'video': [], 'image': [], 'audio': []}}}
        help_text = MediaGen()._format_media_help(cfg, 'comfyui')
        assert '- broken (unclaimed)' in help_text

    # ── BUG_0138: __help must honour the requested backend filter ───────────

    def test_help_filter_empty_renders_all_backends(self):
        """Default (backend_filter='') is unchanged: every BACKEND_MANIFEST entry renders."""
        from agent_cascade.tools.media_backends import BACKEND_MANIFEST
        help_text = MediaGen()._format_media_help(_mg_cfg())
        assert help_text.count('== backend: ') == len(BACKEND_MANIFEST)

    def test_help_filter_single_backend_renders_only_that_one(self):
        """backend_filter='comfyui' renders exactly the comfyui section, no others."""
        help_text = MediaGen()._format_media_help(_mg_cfg(), 'comfyui')
        assert '== backend: comfyui' in help_text
        assert help_text.count('== backend: ') == 1
        for other in ('sdcpp', 'kobold_tts', 'chatterbox'):
            assert f'== backend: {other}' not in help_text

    def test_help_filter_unknown_renders_note_not_all_backends(self):
        """An unknown filter renders NO backend section but a known-backends note."""
        from agent_cascade.tools.media_backends import BACKEND_MANIFEST
        help_text = MediaGen()._format_media_help(_mg_cfg(), 'totally_bogus')
        assert help_text.count('== backend: ') == 0
        known = ', '.join(m['id'] for m in BACKEND_MANIFEST.values())
        assert f'unknown backend "totally_bogus"' in help_text
        assert f'known backends: {known}' in help_text  # exact registry order, verbatim

    def test_help_filter_is_case_insensitive(self):
        """'COMFYUI' behaves like 'comfyui' (formatter lowercases defensively)."""
        help_text = MediaGen()._format_media_help(_mg_cfg(), 'COMFYUI')
        assert '== backend: comfyui' in help_text
        assert help_text.count('== backend: ') == 1

    @pytest.mark.blackbox_exempt('JWB: _format_backend_help is a private formatter; patching it to raise is the only way to drive the matched-section branch; assertion is on observable help text (no unknown-backend note)')
    def test_help_filter_matched_section_raises_suppresses_unknown_note(self):
        """The requested backend exists but its section raises: 0 sections, NO unknown note.

        Locks the `matched = True`-before-the-`try` invariant — a known backend
        whose section fails must never be misreported as an unknown backend.
        """
        tool = MediaGen()
        with patch.object(tool, '_format_backend_help', side_effect=RuntimeError):
            help_text = tool._format_media_help(_mg_cfg(), 'comfyui')
        assert help_text.count('== backend: ') == 0
        assert 'unknown backend' not in help_text

    def test_help_call_threads_backend_param(self):
        """End-to-end: call({'prompt':'__help','backend':'comfyui'}) must thread the
        backend into the formatter — only the comfyui section renders. Locks the
        dispatch line that was the original BUG_0138 defect (backend not threaded)."""
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=_mg_cfg()):
            result = MediaGen().call({'prompt': '__help', 'backend': 'comfyui'})
        help_text = result[0].text
        assert help_text.count('== backend: ') == 1
        assert '== backend: comfyui' in help_text
        for other in ('sdcpp', 'kobold_tts', 'chatterbox'):
            assert f'== backend: {other}' not in help_text

    def test_help_lists_backend_configs_with_json_descriptions(self, tmp_path):
        """T8: __help scans the chatterbox config_dir and lists voices with their JSON descriptions."""
        d = tmp_path / 'voices'
        d.mkdir()
        (d / 'voice_one.json').write_text(json.dumps({'description': 'Test voice one'}), encoding='utf-8')
        cfg = {'chatterbox': {'config_dir': str(d), 'media_types': {'audio': ['voice_one']}}}
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            result = MediaGen().call({'prompt': '__help'})
        help_text = result[0].text
        assert 'backend: chatterbox' in help_text
        assert 'voice_one' in help_text
        assert 'Test voice one' in help_text

    def test_help_lists_voice_samples(self, tmp_path):
        """__help scans chatterbox.voices_dir and lists the reference audio files."""
        d = tmp_path / 'samples'
        d.mkdir()
        for name in ('alpha.wav', 'beta.mp3'):
            (d / name).write_bytes(b'RIFF\x00\x00\x00\x00WAVE')
        cfg = {'chatterbox': {'config_dir': '', 'voices_dir': str(d), 'media_types': {}}}
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            result = MediaGen().call({'prompt': '__help'})
        help_text = result[0].text
        assert 'voice samples (2,' in help_text
        assert f'chatterbox.voices_dir = {d}' in help_text
        assert 'alpha.wav' in help_text
        assert 'beta.mp3' in help_text

    def test_help_voice_samples_count_is_honest_and_overflows(self, tmp_path):
        """Header count is the TRUE total (not a scan cap); only _HELP_MAX_STEMS (40)
        are listed and the remainder is summarized. Guards the uncapped list_voice_samples."""
        d = tmp_path / 'samples'
        d.mkdir()
        for i in range(41):
            (d / f'voice_{i:02d}.wav').write_bytes(b'RIFF\x00\x00\x00\x00WAVE')
        cfg = {'chatterbox': {'config_dir': '', 'voices_dir': str(d), 'media_types': {}}}
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            result = MediaGen().call({'prompt': '__help'})
        help_text = result[0].text
        assert 'voice samples (41,' in help_text
        assert f'chatterbox.voices_dir = {d}' in help_text
        assert help_text.count('    - voice_') == 40
        assert '… (+1 more)' in help_text

    def test_help_ownership_filter_hides_claimed_foreign_stems(self, tmp_path):
        """T9: shared config_dir — stems claimed by kobold_tts must NOT appear in the
        chatterbox section (the ownership filter)."""
        d = tmp_path / 'voices'
        d.mkdir()
        for stem in ('kokoro_default', 'outetts_default'):
            (d / f'{stem}.json').write_text('{}', encoding='utf-8')
        cfg = {'kobold_tts': {'config_dir': str(d),
                              'media_types': {'audio': ['kokoro_default', 'outetts_default']}},
               'chatterbox': {'config_dir': str(d), 'media_types': {}}}
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            result = MediaGen().call({'prompt': '__help'})
        help_text = result[0].text
        chunk = next(p for p in help_text.split('== backend: ') if p.startswith('chatterbox'))
        assert 'kokoro_default' not in chunk
        assert 'outetts_default' not in chunk

    def test_help_availability_list_is_capped(self, tmp_path):
        """T10: 45 on-disk stems -> at most _HELP_MAX_STEMS (40) listed + overflow line."""
        d = tmp_path / 'voices'
        d.mkdir()
        for i in range(45):
            (d / f'voice_{i:02d}.json').write_text('{}', encoding='utf-8')
        cfg = {'chatterbox': {'config_dir': str(d), 'media_types': {}}}
        with patch('agent_cascade.media_gen_config.get_media_gen_config', return_value=cfg):
            result = MediaGen().call({'prompt': '__help'})
        help_text = result[0].text
        assert help_text.count('    - voice_') == 40
        assert '… (+' in help_text  # overflow marker present


# ── list_voice_samples helper (shared by preflight hint + __help) ─────────────

def test_list_voice_samples_uncapped_default_and_cap(tmp_path):
    from agent_cascade.tools.media_backends.base import list_voice_samples
    d = tmp_path / 'v'
    d.mkdir()
    for i in range(45):
        (d / f'voice_{i:02d}.wav').write_bytes(b'RIFF\x00\x00\x00\x00WAVE')
    (d / 'notes.txt').write_text('ignore me')          # non-audio excluded
    assert len(list_voice_samples(d)) == 45            # uncapped default
    assert len(list_voice_samples(d, cap=10)) == 10    # cap bounds the list
    assert list_voice_samples(d)[0] == 'voice_00.wav'  # sorted
    assert list_voice_samples(tmp_path / 'nope') == [] # missing dir -> []
