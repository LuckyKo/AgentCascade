"""Tests for the audio.cpp TTS backend's ``overrides.format`` selector (BUG_0558).

Contract under test:
  * ``overrides.format`` (config block < override, default mp3) is resolved +
    validated in ``preflight`` BEFORE any temp file or subprocess (pre-VRAM).
    Unsupported containers are rejected there.
  * ``run()`` writes the CLI's WAV first, then: ``wav`` → the WAV bytes are
    returned untouched (byte-identical, no ffmpeg, no ``transcoded`` key);
    ``mp3`` → the WAV is transcoded at the boundary by the shared
    ``base.transcode_wav_bytes`` helper (ffmpeg on PATH), the result is a real
    MP3, ``meta['transcoded']`` is set, and the transcoded ``.mp3`` sibling
    self-cleans (media_gen only unlinks ``prepared['out_path']``).
  * A missing ffmpeg raises a friendly ``RuntimeError`` (BUG_0558 R1), not a
    raw ``FileNotFoundError``.

The CLI is WAV-only, so mp3 goes through the shared base helper — the ffmpeg
``subprocess.run`` lives in ``base``, so that is the patch target (the TTS-side
analogue of ``test_media_gen_acemusic.py``'s transcode pin).
"""

import subprocess
from pathlib import Path

import pytest

from agent_cascade.tools.media_backends.base import MediaRequest, is_mp3_bytes
from agent_cascade.tools.media_backends import base, audiocpp_tts
from agent_cascade.tools.media_backends.audiocpp_tts import AudiocppTTSBackend


# ── helpers ──────────────────────────────────────────────────────────────────

def _wav_bytes() -> bytes:
    """Structurally-valid minimal WAV (RIFF/WAVE magic + fmt chunk) padded well
    past the backend's _MIN_AUDIO_BYTES floor so run() accepts it."""
    return b'RIFF\x2e\x00\x00\x00WAVEfmt \x10\x00\x00\x00' + b'\x00' * 160


def _mp3_bytes() -> bytes:
    """Structurally-valid minimal MP3 (ID3v2 tag + MPEG frame sync)."""
    return b'ID3\x03\x00\x00\x00\x00\x00\x00' + b'\xff\xfb\x90\x00' + b'\x00' * 16


@pytest.fixture
def audiocpp_bin(tmp_path):
    """A media_gen config whose binary + model are REAL temp files so the
    ``is_file()`` guards inside preflight pass. Yields ``(config, binary, model)``."""
    binary = tmp_path / 'audiocpp_cli.exe'
    binary.write_text('', encoding='utf-8')  # existence is all preflight checks
    model = tmp_path / 'model.gguf'
    model.write_text('', encoding='utf-8')
    config = {'audiocpp_tts': {
        'binary': str(binary), 'family': 'ming3_tts',
        'models_dir': str(tmp_path), 'model': 'model.gguf',
    }}
    return config, binary, model


def _req(config, *, overrides=None):
    """A plain-TTS request (no reference_file → cloning skipped, so preflight
    reaches the format check)."""
    return MediaRequest(
        media_type='audio', backend_id='audiocpp_tts', config_name=None,
        prompt='hello world', negative_prompt='', config=config, agent_pool=None,
        overrides=overrides,
    )


def _prepared(tmp_path, *, fmt):
    """A MediaRequest whose ``prepared`` mirrors what preflight guarantees, for
    run() tests that skip preflight entirely."""
    wav_out = tmp_path / 'audiocpp_tts_out-test.wav'
    req = MediaRequest(
        media_type='audio', backend_id='audiocpp_tts', config_name=None,
        prompt='hello world', negative_prompt='', config={}, agent_pool=None,
    )
    req.prepared = {
        'argv': ['bin', '--out', str(wav_out)],
        'wav_out_path': str(wav_out),
        'out_path': str(wav_out),
        'fmt': fmt,
        'timeout': 600,
        'family': 'ming3_tts',
        'model': str(tmp_path / 'model.gguf'),
        'device': 0,
        'reference': '',
    }
    return req


class _Proc:
    returncode = 0
    stderr = b''


# ── run(): default mp3 → boundary transcode ──────────────────────────────────

class TestAudiocppRunFormat:
    def test_default_format_transcodes_to_mp3(self, tmp_path, monkeypatch):
        req = _prepared(tmp_path, fmt='mp3')

        def fake_cli(argv, r, *, timeout, **kwargs):
            Path(r.prepared['wav_out_path']).write_bytes(_wav_bytes())
            return _Proc()

        ffmpeg_calls = []

        def fake_ffmpeg(cmd, capture_output):
            ffmpeg_calls.append(cmd)
            Path(cmd[-1]).write_bytes(_mp3_bytes())  # emulate the transcoded dest
            return _Proc()

        monkeypatch.setattr(audiocpp_tts, 'run_registered_subprocess', fake_cli)
        monkeypatch.setattr(base.subprocess, 'run', fake_ffmpeg)

        res = AudiocppTTSBackend().run(req)

        assert ffmpeg_calls, 'the ffmpeg boundary transcode must run for mp3'
        assert res.ext == 'mp3'
        assert res.data == _mp3_bytes()
        assert res.meta['transcoded'] is True
        assert res.meta['bytes'] == len(_mp3_bytes())
        # a genuine MP3 container, not a mislabelled WAV
        assert is_mp3_bytes(res.data)

    def test_transcoded_sibling_self_cleans(self, tmp_path, monkeypatch):
        # media_gen only unlinks prepared['out_path'] (the WAV); the helper must
        # remove the .mp3 it writes beside the source, or it leaks.
        req = _prepared(tmp_path, fmt='mp3')
        wav_out = Path(req.prepared['wav_out_path'])
        dest = wav_out.with_suffix('.mp3')

        def fake_cli(argv, r, *, timeout, **kwargs):
            wav_out.write_bytes(_wav_bytes())
            return _Proc()

        def fake_ffmpeg(cmd, capture_output):
            Path(cmd[-1]).write_bytes(_mp3_bytes())
            return _Proc()

        monkeypatch.setattr(audiocpp_tts, 'run_registered_subprocess', fake_cli)
        monkeypatch.setattr(base.subprocess, 'run', fake_ffmpeg)

        AudiocppTTSBackend().run(req)

        assert not dest.exists(), 'the transcoded .mp3 sibling must self-clean'

    def test_explicit_wav_is_byte_identical_no_transcode(self, tmp_path, monkeypatch):
        wav_bytes = _wav_bytes()
        req = _prepared(tmp_path, fmt='wav')

        def fake_cli(argv, r, *, timeout, **kwargs):
            Path(r.prepared['wav_out_path']).write_bytes(wav_bytes)
            return _Proc()

        ffmpeg_calls = []

        def fake_ffmpeg(cmd, capture_output):  # would break byte-identity if called
            ffmpeg_calls.append(cmd)
            return _Proc()

        monkeypatch.setattr(audiocpp_tts, 'run_registered_subprocess', fake_cli)
        monkeypatch.setattr(base.subprocess, 'run', fake_ffmpeg)

        res = AudiocppTTSBackend().run(req)

        assert ffmpeg_calls == [], 'the WAV path must never invoke ffmpeg'
        assert res.ext == 'wav'
        assert res.data == wav_bytes          # byte-for-byte the CLI's WAV
        assert 'transcoded' not in res.meta

    def test_missing_ffmpeg_raises_friendly(self, tmp_path, monkeypatch):
        req = _prepared(tmp_path, fmt='mp3')

        def fake_cli(argv, r, *, timeout, **kwargs):
            Path(r.prepared['wav_out_path']).write_bytes(_wav_bytes())
            return _Proc()

        def missing_ffmpeg(cmd, capture_output):
            raise FileNotFoundError(2, 'No such file or directory: ffmpeg')

        monkeypatch.setattr(audiocpp_tts, 'run_registered_subprocess', fake_cli)
        monkeypatch.setattr(base.subprocess, 'run', missing_ffmpeg)

        with pytest.raises(RuntimeError) as e:
            AudiocppTTSBackend().run(req)
        assert 'ffmpeg' in str(e.value) and 'PATH' in str(e.value)


# ── preflight: format validation (pre-VRAM, before any subprocess/temp file) ─

class TestAudiocppPreflightFormat:
    def test_invalid_format_rejected_in_preflight(self, audiocpp_bin, monkeypatch):
        config, _, _ = audiocpp_bin
        # mkstemp must NOT run: assert the failure happens before a temp WAV exists
        # and before any subprocess. Patch tempfile.mkstemp to catch out-of-order.
        def boom(*a, **k):
            raise AssertionError('mkstemp called before format validation')
        monkeypatch.setattr(audiocpp_tts.tempfile, 'mkstemp', boom)

        for bad in ('opus', 'flac'):
            req = _req(config, overrides={'format': bad})
            with pytest.raises(RuntimeError) as e:
                AudiocppTTSBackend().preflight(req)
            assert 'unsupported' in str(e.value) and bad in str(e.value)

    def test_valid_formats_recorded_on_prepared(self, audiocpp_bin):
        config, _, _ = audiocpp_bin
        for good in ('mp3', 'wav'):
            req = _req(config, overrides={'format': good})
            AudiocppTTSBackend().preflight(req)
            assert req.prepared['fmt'] == good
            # the WAV is still cleaned by media_gen via out_path
            assert req.prepared['out_path'] == req.prepared['wav_out_path']

    def test_default_format_is_mp3(self, audiocpp_bin):
        config, _, _ = audiocpp_bin
        req = _req(config)  # no overrides.format
        AudiocppTTSBackend().preflight(req)
        assert req.prepared['fmt'] == 'mp3'
