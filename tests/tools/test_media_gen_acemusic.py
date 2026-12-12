"""Tests for the ACE-Music one-shot backend (media_gen text→song).

Contract under test (one-shot file-output, like audiocpp_tts):
  * preflight resolves python + models_dir to absolute and checks existence
    BEFORE any VRAM touch (invariant I1); models_dir must carry the bits-selected
    LM folder (lm-int4/lm-int8/lm), dit/ and decoder/ each with config.json
    (drafter/ optional) — the error names what is missing. Builds the argv
    (single-token --flag=value form, incl. --target) for caption +
    optional lyrics/duration/seed/bits/backend/lm-backend/staged,
    stashes a fresh session dir (music.<fmt> lands there), resolves the GPU
    ``device`` knob (NOT a CLI flag — it reaches the subprocess as
    CUDA_VISIBLE_DEVICES), and resolves the
    timeout with the long backend-specific default (1800 s) when neither the
    block nor the top-level UI value is set.
  * run() executes via the registered-subprocess helper, trusts BOTH exit 0
    and a real music.<fmt> artifact (RIFF/WAVE, ID3/frame-sync), returns the
    bytes with ext=<fmt>, and rmtrees the session dir on every path
    (success, bad exit, timeout, bad file). Default format is mp3; an older
    CLI without --format falls back to WAV + an ffmpeg boundary transcode.

All external I/O is mocked (run_registered_subprocess patched; stub interpreter
and stub model layout on tmp_path). No real interpreter, model, or GPU is touched.
"""

import subprocess
from pathlib import Path

import pytest

from agent_cascade.tools.media_backends.base import MediaRequest
from agent_cascade.tools.media_backends import resolve_backend, BACKEND_MANIFEST
import agent_cascade.tools.media_backends.acemusic as _ac
from agent_cascade.tools.media_backends.acemusic import AcemusicBackend


# ── fixtures / helpers ───────────────────────────────────────────────────────

def _make_stub_models(models_dir: Path, *, skip=(), bits=None):
    """HF-repo layout: each required subfolder gets a config.json. The LM
    folder depends on ``bits`` (4→lm-int4, 8→lm-int8, else lm); ``skip`` omits
    named subfolders' config.json to simulate an incomplete download."""
    lm_subdir = 'lm-int4' if bits == 4 else 'lm-int8' if bits == 8 else 'lm'
    for sub in (lm_subdir, 'dit', 'decoder'):
        (models_dir / sub).mkdir(parents=True, exist_ok=True)
        if sub not in skip:
            (models_dir / sub / 'config.json').write_text('{}', encoding='utf-8')
    return models_dir


def _make_cfg(tmp_path, *, block_over=None, bits=None):
    """Config with stub interpreter + complete stub models_dir; block_over
    patches/adds keys on the acemusic block; bits picks the LM folder."""
    python = tmp_path / 'python.exe'
    python.write_text('', encoding='utf-8')  # existence is all preflight checks
    models = _make_stub_models(tmp_path / 'models', bits=bits)
    block = {'python': str(python), 'models_dir': str(models)}
    block.update(block_over or {})
    return {'acemusic': block}, python, models


def _req(config, **over):
    req = MediaRequest(
        media_type='', backend_id='acemusic', config_name=None,
        prompt='upbeat synthwave with female vocals', negative_prompt='',
        config=config, agent_pool=None,
    )
    for k, v in over.items():
        setattr(req, k, v)
    return req


def _wav_bytes():
    """Structurally-valid minimal WAV (RIFF/WAVE magic + fmt chunk)."""
    return b'RIFF\x2e\x00\x00\x00WAVEfmt \x10\x00\x00\x00' + b'\x00' * 16


def _mp3_bytes():
    """Structurally-valid minimal MP3 (ID3v2 tag + MPEG frame sync)."""
    return b'ID3\x03\x00\x00\x00\x00\x00\x00' + b'\xff\xfb\x90\x00' + b'\x00' * 16


@pytest.fixture
def sessioned(tmp_path, monkeypatch):
    """Redirect preflight's mkdtemp into pytest's tmp_path so no real temp dirs
    leak, and pre-create the session dir so run() tests can stage music.wav."""
    session = tmp_path / 'acemusic_session'
    monkeypatch.setattr(_ac.tempfile, 'mkdtemp',
                        lambda prefix='', *a, **k: str(session))
    return session


def _preflight(config, monkeypatch, sessioned, **req_over):
    """Run the real preflight against stubs; returns (backend, req)."""
    backend = AcemusicBackend()
    req = _req(config, **req_over)
    backend.preflight(req)
    return backend, req


# ── registry / type wiring ───────────────────────────────────────────────────

class TestAcemusicRegistry:
    def test_resolve_backend_audio(self):
        req = _req({})
        backend = resolve_backend(req)
        assert backend.id == 'acemusic'
        assert req.media_type == 'audio'

    def test_release_dance_armed_by_default(self):
        """VRAM gating in this codebase is release_model_around_call (there is no
        server_backed/requires_vram attribute); default True + a blocking
        subprocess.run in run() = models fully gone before the LLM reloads."""
        manifest = BACKEND_MANIFEST['acemusic']
        assert manifest['defaults'].get('release_model_around_call') is True


# ── preflight: argv ──────────────────────────────────────────────────────────

class TestAcemusicPreflightArgv:
    def test_minimal_argv(self, tmp_path, monkeypatch, sessioned):
        config, python, models = _make_cfg(tmp_path)
        backend, req = _preflight(config, monkeypatch, sessioned)
        argv = req.prepared['argv']
        assert argv[:3] == [str(python), '-m', 'acemusic.generate']
        assert f'--models={models}' in argv
        assert f'--target={models / 'lm'}' in argv  # bits unset → BF16 lm/
        assert '--caption=upbeat synthwave with female vocals' in argv
        assert f'--out={sessioned}' in argv
        assert '--quiet' in argv
        # Optional flags are absent when unset.
        for flag in ('--lyrics', '--duration', '--seed', '--bits', '--backend',
                     '--lm-backend', '--device', '--staged'):
            assert not any(tok == flag or tok.startswith(flag + '=') for tok in argv)
        # Backend default format is mp3 (the CLI's own default stays wav).
        assert '--format=mp3' in argv
        assert req.prepared['ext'] == 'mp3'
        assert req.prepared['session_dir'] == str(sessioned)

    def test_full_argv(self, tmp_path, monkeypatch, sessioned):
        config, python, models = _make_cfg(tmp_path, block_over={
            'bits': 8, 'backend': 'pytorch', 'lm_backend': 'vllm',
            'staged': True, 'device': 1,
        }, bits=8)
        backend, req = _preflight(
            config, monkeypatch, sessioned,
            overrides={'lyrics': '[verse]\nla la la', 'duration': 120, 'seed': 42},
        )
        argv = req.prepared['argv']
        for expected in (
            f'--models={models}',
            f'--target={models / 'lm-int8'}',
            '--caption=upbeat synthwave with female vocals',
            '--lyrics=[verse]\nla la la',
            '--duration=120',
            '--seed=42',
            '--format=mp3',
            '--bits=8',
            '--backend=pytorch',
            '--lm-backend=vllm',
            '--staged',
            f'--out={sessioned}',
            '--quiet',
        ):
            assert expected in argv, f'missing {expected!r} in {argv}'
        # device is NOT a CLI flag: resolved into prepared, never into argv.
        assert req.prepared['device'] == 1
        assert not any(t.startswith('--device') for t in argv)

    def test_string_bits_coerces_to_int8_folder(self, tmp_path, monkeypatch, sessioned):
        """bits arriving as a string ("8" from LLM overrides) must coerce to the
        int8 folder, not fall through to BF16 lm/ (which would silently load the
        wrong weights and fail post-I1)."""
        config, python, models = _make_cfg(tmp_path, block_over={'bits': '8'}, bits=8)
        backend, req = _preflight(config, monkeypatch, sessioned)
        argv = req.prepared['argv']
        assert f'--target={models / 'lm-int8'}' in argv
        assert '--bits=8' in argv  # raw value forwarded verbatim

    def test_overrides_win_over_block(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path, block_over={'duration': 90, 'seed': 1})
        backend, req = _preflight(
            config, monkeypatch, sessioned, overrides={'duration': 120, 'seed': 0},
        )
        argv = req.prepared['argv']
        assert '--duration=120' in argv and '--duration=90' not in argv
        # presence-gated: seed=0 is a legitimate value and MUST be passed.
        assert '--seed=0' in argv and '--seed=1' not in argv

    def test_empty_lyrics_skipped(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path)
        for lyrics in ('', '   ', None):
            backend, req = _preflight(
                config, monkeypatch, sessioned, overrides={'lyrics': lyrics},
            )
            assert not any(t.startswith('--lyrics') for t in req.prepared['argv'])

    def test_caption_value_never_split(self, tmp_path, monkeypatch, sessioned):
        # Arbitrary text starting with '-' stays ONE argv token (single-token form).
        config, _, _ = _make_cfg(tmp_path)
        backend, req = _preflight(
            config, monkeypatch, sessioned,
            overrides={'lyrics': '-intro riff-'},
            prompt='a song about -dash- =symbols=',
        )
        argv = req.prepared['argv']
        assert '--caption=a song about -dash- =symbols=' in argv
        assert '--lyrics=-intro riff-' in argv

    def test_format_override_and_default(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path)
        backend, req = _preflight(config, monkeypatch, sessioned,
                                  overrides={'format': 'wav'})
        assert '--format=wav' in req.prepared['argv']
        assert req.prepared['ext'] == 'wav'
        backend, req = _preflight(config, monkeypatch, sessioned,
                                  overrides={'format': 'mp3'})
        assert '--format=mp3' in req.prepared['argv']
        assert req.prepared['ext'] == 'mp3'
        with pytest.raises(RuntimeError, match='unsupported'):
            _preflight(config, monkeypatch, sessioned, overrides={'format': 'ogg'})


# ── preflight: validation (all pre-VRAM, I1) ─────────────────────────────────

class TestAcemusicPreflightValidation:
    def test_missing_python_key(self, tmp_path, monkeypatch, sessioned):
        config = {'acemusic': {'models_dir': str(tmp_path)}}
        with pytest.raises(RuntimeError, match='acemusic.python'):
            _preflight(config, monkeypatch, sessioned)

    def test_python_not_found(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path)
        config['acemusic']['python'] = str(tmp_path / 'nope' / 'python.exe')
        with pytest.raises(RuntimeError, match='interpreter not found'):
            _preflight(config, monkeypatch, sessioned)

    def test_models_dir_not_found(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path)
        config['acemusic']['models_dir'] = str(tmp_path / 'missing_models')
        with pytest.raises(RuntimeError, match='models_dir not found'):
            _preflight(config, monkeypatch, sessioned)

    def test_models_dir_missing_required_subfolder(self, tmp_path, monkeypatch, sessioned):
        python = tmp_path / 'python.exe'
        python.write_text('', encoding='utf-8')
        models = _make_stub_models(tmp_path / 'models', skip=('dit', 'decoder'))
        config = {'acemusic': {'python': str(python), 'models_dir': str(models)}}
        with pytest.raises(RuntimeError, match=r'dit/config\.json.*decoder/config\.json'):
            _preflight(config, monkeypatch, sessioned)

    def test_relative_paths_resolve_against_project_root(self, tmp_path, monkeypatch, sessioned):
        python = tmp_path / 'python.exe'
        python.write_text('', encoding='utf-8')
        models = _make_stub_models(tmp_path / 'models')
        config = {'acemusic': {'python': 'relative/python.exe',
                               'models_dir': str(models)}}
        # Relative interpreter → _project_root()/relative/python.exe → missing.
        with pytest.raises(RuntimeError, match='interpreter not found'):
            _preflight(config, monkeypatch, sessioned)


# ── preflight: timeout ───────────────────────────────────────────────────────

class TestAcemusicPreflightTimeout:
    def test_backend_default_when_unset(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path)
        assert 'timeout' not in config  # no top-level UI value either
        backend, req = _preflight(config, monkeypatch, sessioned)
        assert req.prepared['timeout'] == _ac._DEFAULT_TIMEOUT == 1800.0

    def test_block_wins_over_toplevel_wins_over_default(self, tmp_path, monkeypatch, sessioned):
        config, _, _ = _make_cfg(tmp_path)
        config['timeout'] = 300
        backend, req = _preflight(config, monkeypatch, sessioned)
        assert req.prepared['timeout'] == 300.0
        config['acemusic']['timeout'] = 900
        backend, req = _preflight(config, monkeypatch, sessioned)
        assert req.prepared['timeout'] == 900.0


# ── preflight/run: GPU device knob ───────────────────────────────────────────

class TestAcemusicGpuDevice:
    """``device`` is NOT a CLI flag — it must reach the generation subprocess
    as CUDA_VISIBLE_DEVICES on the child's environment."""

    def test_device_one_reaches_subprocess_env(self, tmp_path, monkeypatch,
                                               sessioned):
        sessioned.mkdir()
        config, _, _ = _make_cfg(tmp_path, block_over={'device': 1})
        backend, req = _preflight(config, monkeypatch, sessioned)
        envs = []

        def fake_run(argv, r, *, timeout, **kwargs):
            envs.append(kwargs.get('env', {}))
            fmt = r.prepared['ext']
            sess_sub = Path(r.prepared['session_dir']) / 'sessstub'
            sess_sub.mkdir(parents=True, exist_ok=True)
            (sess_sub / f'music.{fmt}').write_bytes(_mp3_bytes())
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        monkeypatch.setattr(_ac, 'run_registered_subprocess', fake_run)
        backend.run(req)
        assert len(envs) == 1
        assert envs[0]['CUDA_VISIBLE_DEVICES'] == '1'

    def test_device_unset_defaults_to_zero(self, tmp_path, monkeypatch,
                                           sessioned):
        sessioned.mkdir()
        config, _, _ = _make_cfg(tmp_path)  # no device key at all
        backend, req = _preflight(config, monkeypatch, sessioned)
        envs = []

        def fake_run(argv, r, *, timeout, **kwargs):
            envs.append(kwargs.get('env', {}))
            fmt = r.prepared['ext']
            sess_sub = Path(r.prepared['session_dir']) / 'sessstub'
            sess_sub.mkdir(parents=True, exist_ok=True)
            (sess_sub / f'music.{fmt}').write_bytes(_mp3_bytes())
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        monkeypatch.setattr(_ac, 'run_registered_subprocess', fake_run)
        backend.run(req)
        assert envs[0]['CUDA_VISIBLE_DEVICES'] == '0'

    def test_device_override_wins_over_block(self, tmp_path, monkeypatch,
                                             sessioned):
        config, _, _ = _make_cfg(tmp_path, block_over={'device': 1})
        backend, req = _preflight(config, monkeypatch, sessioned,
                                  overrides={'device': 2})
        assert req.prepared['device'] == 2

    def test_fallback_path_also_gets_device_env(self, tmp_path, monkeypatch,
                                                sessioned):
        """The WAV-only fallback re-run must carry the same CUDA_VISIBLE_DEVICES."""
        sessioned.mkdir()
        config, _, _ = _make_cfg(tmp_path, block_over={'device': 1})
        backend, req = _preflight(config, monkeypatch, sessioned)
        envs = []

        def fake_run(argv, r, *, timeout, **kwargs):
            envs.append(kwargs.get('env', {}))
            if any(t.startswith('--format=') for t in argv):
                return subprocess.CompletedProcess(
                    argv, 2, b'', b'error: unrecognized arguments: --format=mp3')
            sess_sub = Path(r.prepared['session_dir']) / 'sessstub'
            sess_sub.mkdir(parents=True, exist_ok=True)
            (sess_sub / 'music.wav').write_bytes(_wav_bytes())
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        class _Proc:
            returncode = 0
            stderr = b''

        monkeypatch.setattr(_ac, 'run_registered_subprocess', fake_run)
        monkeypatch.setattr(_ac.subprocess, 'run',
                            lambda cmd, capture_output: (_Proc(),
                                                         Path(cmd[-1]).write_bytes(_mp3_bytes()))[0])
        backend.run(req)
        assert len(envs) == 2
        assert all(e['CUDA_VISIBLE_DEVICES'] == '1' for e in envs)


# ── run() ────────────────────────────────────────────────────────────────────

def _run_with_stub(tmp_path, monkeypatch, sessioned, *, exit_code=0,
                   write_audio=True, audio_bytes=None, stderr=b'boom', overrides=None):
    """preflight (stubs) + run with run_registered_subprocess patched to emulate
    the CLI: writes music.<ext> into a generated session subdir and returns
    ``exit_code`` (the real CLI writes <out>/<session_id>/music.<fmt>)."""
    config, _, _ = _make_cfg(tmp_path)
    backend, req = _preflight(config, monkeypatch, sessioned, overrides=overrides)

    def fake_run(argv, r, *, timeout, **kwargs):
        if write_audio:
            fmt = r.prepared['ext']
            sess_sub = Path(r.prepared['session_dir']) / 'sessstub'
            sess_sub.mkdir(parents=True, exist_ok=True)
            (sess_sub / f'music.{fmt}').write_bytes(
                audio_bytes if audio_bytes is not None
                else (_mp3_bytes() if fmt == 'mp3' else _wav_bytes()))
        return subprocess.CompletedProcess(argv, exit_code, b'{"ok": true}', stderr)

    monkeypatch.setattr(_ac, 'run_registered_subprocess', fake_run)
    return backend.run(req)


class TestAcemusicRun:
    def test_reads_default_mp3_and_cleans_session(self, tmp_path, monkeypatch, sessioned):
        sessioned.mkdir()
        result = _run_with_stub(tmp_path, monkeypatch, sessioned)
        assert result.ext == 'mp3'
        assert result.data == _mp3_bytes()
        assert result.meta['bytes'] == len(_mp3_bytes())
        assert not sessioned.exists()  # session dir rmtree'd on success

    def test_explicit_wav_unchanged_behavior(self, tmp_path, monkeypatch, sessioned):
        sessioned.mkdir()
        result = _run_with_stub(tmp_path, monkeypatch, sessioned,
                                overrides={'format': 'wav'})
        assert result.ext == 'wav'
        assert result.data == _wav_bytes()
        assert not sessioned.exists()

    def test_nonzero_exit_raises_and_cleans(self, tmp_path, monkeypatch, sessioned):
        sessioned.mkdir()
        with pytest.raises(RuntimeError, match='exit 2') as exc:
            _run_with_stub(tmp_path, monkeypatch, sessioned,
                           exit_code=2, stderr=b'CUDA OOM', write_audio=False)
        assert 'CUDA OOM' in str(exc.value)
        assert not sessioned.exists()

    def test_timeout_raises_and_cleans(self, tmp_path, monkeypatch, sessioned):
        sessioned.mkdir()
        config, _, _ = _make_cfg(tmp_path)
        backend, req = _preflight(config, monkeypatch, sessioned)

        def fake_run(argv, r, *, timeout, **kwargs):
            raise _ac.subprocess.TimeoutExpired(argv, timeout)

        monkeypatch.setattr(_ac, 'run_registered_subprocess', fake_run)
        with pytest.raises(TimeoutError, match='timed out'):
            backend.run(req)
        assert not sessioned.exists()

    def test_missing_artifact_raises_and_cleans(self, tmp_path, monkeypatch, sessioned):
        sessioned.mkdir()
        with pytest.raises(RuntimeError, match='no music\\.mp3'):
            _run_with_stub(tmp_path, monkeypatch, sessioned, write_audio=False)
        assert not sessioned.exists()

    def test_corrupt_artifact_raises_and_cleans(self, tmp_path, monkeypatch, sessioned):
        sessioned.mkdir()
        with pytest.raises(RuntimeError, match='not a valid MP3'):
            _run_with_stub(tmp_path, monkeypatch, sessioned,
                           audio_bytes=b'NOT A WAVE FILE AT ALL' * 8)
        assert not sessioned.exists()

    def test_validation_rejects_wrong_container(self, tmp_path, monkeypatch, sessioned):
        """mp3 gate rejects RIFF bytes; wav gate rejects MP3 bytes."""
        sessioned.mkdir()
        with pytest.raises(RuntimeError, match='not a valid WAV'):
            _run_with_stub(tmp_path, monkeypatch, sessioned,
                           overrides={'format': 'wav'}, audio_bytes=_mp3_bytes())
        sessioned.mkdir()
        with pytest.raises(RuntimeError, match='not a valid MP3'):
            _run_with_stub(tmp_path, monkeypatch, sessioned, audio_bytes=_wav_bytes())

    def test_old_cli_fallback_transcodes_and_logs(self, tmp_path, monkeypatch,
                                                  sessioned, caplog):
        """CLI without --format (argparse 'unrecognized arguments') → re-run
        WAV-only, transcode via ffmpeg at the boundary, log the path taken."""
        sessioned.mkdir()
        config, _, _ = _make_cfg(tmp_path)
        backend, req = _preflight(config, monkeypatch, sessioned)
        calls = []

        def fake_run(argv, r, *, timeout, **kwargs):
            calls.append(argv)
            if any(t.startswith('--format=') for t in argv):
                return subprocess.CompletedProcess(
                    argv, 2, b'', b'error: unrecognized arguments: --format=mp3')
            sess_sub = Path(r.prepared['session_dir']) / 'sessstub'
            sess_sub.mkdir(parents=True, exist_ok=True)
            (sess_sub / 'music.wav').write_bytes(_wav_bytes())
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        monkeypatch.setattr(_ac, 'run_registered_subprocess', fake_run)

        class _Proc:
            returncode = 0
            stderr = b''

        def fake_ffmpeg(cmd, capture_output):
            Path(cmd[-1]).write_bytes(_mp3_bytes())  # emulate the transcode
            return _Proc()

        monkeypatch.setattr(_ac.subprocess, 'run', fake_ffmpeg)
        with caplog.at_level('INFO',
                             logger='agent_cascade.tools.media_backends.acemusic'):
            result = backend.run(req)
        assert result.ext == 'mp3' and result.data == _mp3_bytes()
        assert result.meta.get('transcoded') is True
        assert len(calls) == 2
        assert not any(t.startswith('--format=') for t in calls[1])
        assert 'transcoding' in caplog.text
        assert not sessioned.exists()
