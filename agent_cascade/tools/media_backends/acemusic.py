"""
ACE-Music V1 Flash backend for ``media_gen`` — one-shot text-to-song CLI (mp3/wav/flac; default mp3).

Generates a whole song (caption + optional lyrics, up to ~10 min, 48 kHz stereo)
via ``python -m acemusic.generate`` — a ONE-SHOT process, exactly like the
chatterbox / audiocpp_tts one-shot TTS backends. The module loads the
LM + DiT + decoder pipeline for one song, writes ``<out>/<session_id>/music.wav``
and EXITS;
the OS reclaims all VRAM/RAM when the process dies, which is what the VRAM
release/reload dance needs. The repo's persistent-service form (``acemusic run``)
is deliberately NOT used: it keeps the models resident after the job, double-
managing GPU state against AC's release/reload.

Output contract: the CLI writes ``<session_dir>/<session_id>/music.<format>`` into a
generated per-run session subdir. The backend DEFAULTS to mp3 (``overrides.format``
selects wav/mp3/flac; the CLI itself still defaults to wav, so ``--format`` is always
passed). ``run()`` locates the artifact by globbing ``music.<fmt>``, reads it back,
validates the container magic (RIFF/WAVE, ID3/frame-sync, fLaC) and returns the
bytes; the session dir is removed in a ``finally`` (success AND error paths).
Older CLIs without ``--format`` (argparse "unrecognized arguments") or a failed
native write fall back to WAV + an ffmpeg boundary transcode; the path taken is
logged. Success requires BOTH exit 0 and a valid artifact on disk — exit 0 alone
is never trusted.

argv contract (verified against acemusic/generate.py +
``backend/__init__.py::add_model_arguments``)::

    <python> -m acemusic.generate --models=<models_dir> --target=<models_dir>/lm-<width>
        --caption=<prompt> [--format=<wav|mp3|flac>] [--lyrics=<text>] [--duration=<s>] [--seed=<n>]
        [--bits=<4|8|16>] [--backend=<mlx|pytorch|cpp>] [--lm-backend=<...>]
        [--staged] --out=<session_dir> --quiet

All flag values use the single-token ``--flag=value`` form (mirrors chatterbox):
``--caption``/``--lyrics`` carry arbitrary text that may start with '-' and must
not be misparsed as an option. ``--quiet`` keeps the model logs on the child's
stderr; the JSON summary on stdout is never parsed (the audio comes from the
file). ``--models`` points at the HF repo layout: the quantised LM folder
(``lm-int4``/``lm-int8``/``lm`` by ``bits``), ``dit/`` and ``decoder/`` each
with a ``config.json`` (``drafter/`` optional) — the LM folder is selected via
``--target`` and validated in ``preflight`` BEFORE any VRAM touch (invariant I1).
The backend knobs (``bits``/``backend``/``lm_backend``/``staged``) are
config-only; the CLI auto-selects them when unset, so the minimal config is
python + models_dir (+ bits, to pick the LM folder). ``device`` is a GPU
select: it is NOT a CLI flag — it reaches the generation subprocess as
``CUDA_VISIBLE_DEVICES`` on its environment.

Generation is SLOW (cold load of a multi-GB pipeline + a full song), so the
default timeout when nothing else configures one is ``_DEFAULT_TIMEOUT`` (>=1800 s).

Music is *audio* (the canonical three-type vocabulary): agent-facing usage
mirrors the comfyui/YuE2 music path — ``prompt`` = the song description,
``overrides.lyrics`` = lyric text with [verse]/[chorus] tags.
"""

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .base import (
    MediaBackend, MediaRequest, MediaResult, resolve_media_timeout,
    _project_root, is_wav_bytes, run_registered_subprocess,
)
from .manifest import BackendManifest, FieldSpec

#: ``dit/`` and ``decoder/`` are bits-independent; the LM subfolder depends on
#: the vLLM quantised width (4→lm-int4, 8→lm-int8, 16/unset→lm = BF16).
#: ``drafter/`` is resolved automatically by the CLI when present.
def _lm_subdir_for_bits(bits):
    """Map the LM ``bits`` width to its weight subfolder (vLLM compressed-tensors layout)."""
    try:
        bits = int(bits)  # config JSON / LLM overrides may deliver a string ("8")
    except (TypeError, ValueError):
        pass
    if bits == 4:
        return 'lm-int4'
    if bits == 8:
        return 'lm-int8'
    return 'lm'

log = logging.getLogger(__name__)

#: Supported containers (mirrors the acemusic CLI --format choices) and the
#: backend default: Maine directive — default the generator to mp3.
_FORMATS = ('wav', 'mp3', 'flac')
_DEFAULT_FORMAT = 'mp3'


def is_mp3_bytes(data: bytes) -> bool:
    """True if ``data`` looks like a real MP3 (ID3v2 tag or MPEG frame sync)."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 2:
        return False
    if len(data) >= 3 and bytes(data[:3]) == b'ID3':
        return True
    return data[0] == 0xFF and (data[1] & 0xE0) == 0xE0  # frame sync: 0xFF Ex/Fx


def _is_audio_bytes(data: bytes, fmt: str) -> bool:
    """Container-magic gate for the chosen output format."""
    if fmt == 'wav':
        return is_wav_bytes(data)
    if fmt == 'mp3':
        return is_mp3_bytes(data)
    return (isinstance(data, (bytes, bytearray)) and len(data) >= 4
            and bytes(data[:4]) == b'fLaC')


def _magic_hint(fmt: str) -> str:
    return {'wav': 'RIFF/WAVE magic', 'mp3': 'ID3/MPEG frame-sync magic',
            'flac': "'fLaC' magic"}.get(fmt, 'container magic')

#: Config/override key → CLI flag. Presence (not truthiness) gates the flag:
#: seed=0 and other 0-valued knobs are legitimate values that must still be passed.
#: (lyrics is the exception — an empty lyric string carries no content, see _build_argv.)
_FLAG_KEYS = {
    'format': '--format',
    'lyrics': '--lyrics',
    'duration': '--duration',
    'seed': '--seed',
    'bits': '--bits',
    'backend': '--backend',
    'lm_backend': '--lm-backend',
}

#: Bare (store-true) flag, emitted only when truthy — never ``--staged=value``.
_STAGED_FLAG = '--staged'

#: Backend-specific default timeout when NEITHER ``acemusic.timeout`` NOR the
#: top-level UI timeout is configured: the cold load alone (multi-GB LM+DiT+
#: decoder) plus full-song generation needs far longer than the shared 900 s.
_DEFAULT_TIMEOUT = 1800.0


class AcemusicBackend(MediaBackend):
    id = 'acemusic'
    media_types = ('audio',)

    manifest = BackendManifest(
        label='ACE Music (one-shot)',
        note='ACE-Music V1 Flash one-shot CLI — text→whole-song (mp3 default; wav/flac on request). Local subprocess.',
        connection_fields=(
            FieldSpec(key='python', label='Python Interpreter', kind='path', required=True,
                      placeholder='.../acemusic_env/Scripts/python.exe',
                      help='Interpreter of an environment with acemusic installed '
                           '(the CLI runs as python -m acemusic.generate).'),
            FieldSpec(key='models_dir', label='Song Models', kind='path', required=True,
                      placeholder='N:/work/stuff/Beta/audio/ace-music-v1-flash',
                      help='HF repo layout directory: the LM folder (lm-int4/lm-int8/lm '
                           'by bits), dit/, decoder/ each with config.json '
                           '(drafter/ optional, auto-resolved when present).'),
        ),
        advanced_fields=(
            FieldSpec(key='bits', label='LM Precision', kind='number',
                      placeholder='8',
                      help='LM width for vLLM: 4→lm-int4, 8→lm-int8, 16/unset→lm (BF16). '
                           'Selects the LM folder via --target.'),
            FieldSpec(key='backend', label='Inference Backend', kind='text',
                      placeholder='pytorch',
                      help='mlx | pytorch | cpp. Auto-selected when unset.'),
            FieldSpec(key='lm_backend', label='LM Backend', kind='text',
                      placeholder='vllm',
                      help='mlx | vllm | transformers | cpp | nanovllm. Auto-selected when unset.'),
            FieldSpec(key='staged', label='Staged generation', kind='checkbox',
                      help='Pass --staged to the CLI. Unset = CLI default.'),
            FieldSpec(key='device', label='GPU Device', kind='number',
                      placeholder='0', min=0, max=8, step=1,
                      help='CUDA device index for the generation subprocess '
                           '(sets CUDA_VISIBLE_DEVICES). 0/unset = GPU 0.'),
            FieldSpec(key='timeout', label='Timeout (s)', kind='number',
                      min=60, max=7200, step=60),
            FieldSpec(key='release_model_around_call',
                      label='Free VRAM around the call', kind='checkbox'),
        ),
        availability='none',
        agent_args=('prompt', 'overrides'),
        overrides_keys=('lyrics', 'duration', 'seed', 'format'),
        usage_hints=(('audio', 'prompt="<song description>", '
                               'overrides={"lyrics": "[verse]\\n<lyrics>", "duration": 120}'),),
        defaults={'release_model_around_call': True},
    )

    def describe(self) -> str:
        return 'ACE-Music V1 Flash (one-shot CLI, text→song, default mp3)'

    def preflight(self, req: MediaRequest) -> None:
        block = (req.config or {}).get('acemusic') or {}

        # ── Resolve the interpreter to an absolute path and check it exists (I1). ──
        python = block.get('python')
        if not python or not isinstance(python, str):
            raise RuntimeError(
                'No ACE-Music interpreter configured. Set acemusic.python in '
                'media_gen.json (the python of an env with acemusic installed, '
                'e.g. N:/work/WD/acemusic/acemusic_env/Scripts/python.exe).'
            )
        python_path = Path(python)
        if not python_path.is_absolute():
            python_path = _project_root() / python_path
        if not python_path.is_file():
            raise RuntimeError(f"ACE-Music interpreter not found: {python_path}")

        # ── models_dir must exist and carry the required pipeline subfolders
        #     (each with config.json) — checked BEFORE any VRAM touch (I1) so a
        #     half-installed model set fails without unloading the LLM. ──
        models_dir = block.get('models_dir')
        if not models_dir or not isinstance(models_dir, str):
            raise RuntimeError(
                'acemusic.models_dir is required (the HF repo layout directory '
                'containing lm/, dit/ and decoder/, each with a config.json).'
            )
        models_path = Path(models_dir)
        if not models_path.is_absolute():
            models_path = _project_root() / models_path
        if not models_path.is_dir():
            raise RuntimeError(f"ACE-Music models_dir not found: {models_path}")

        # ── Merge values: config block < explicit overrides (presence-gated). ──
        merged: dict = {}
        for key in _FLAG_KEYS:
            if key in block:
                merged[key] = block[key]
        if isinstance(req.overrides, dict):
            for key in _FLAG_KEYS:
                if key in req.overrides:
                    merged[key] = req.overrides[key]

        # ── Format: block < overrides, backend default mp3. The CLI's own
        #     default stays wav, so --format=<fmt> is ALWAYS passed. ──
        fmt = str(merged.get('format') or _DEFAULT_FORMAT).lower()
        if fmt not in _FORMATS:
            raise RuntimeError(
                f"acemusic format '{fmt}' unsupported; choose one of "
                + '/'.join(_FORMATS) + '.'
            )
        merged['format'] = fmt

        # ── Validate the pipeline subfolders (each with a config.json) — the LM
        #     folder depends on the LM bits width. Checked BEFORE any VRAM touch
        #     (I1) so a half-installed set fails without unloading the LLM. ──
        lm_subdir = _lm_subdir_for_bits(merged.get('bits'))
        missing = [
            sub for sub in (lm_subdir, 'dit', 'decoder')
            if not (models_path / sub / 'config.json').is_file()
        ]
        if missing:
            raise RuntimeError(
                f"ACE-Music models_dir '{models_path}' is not a complete pipeline: "
                f"missing {'/'.join(sub + '/config.json' for sub in missing)}. "
                f"Required: {lm_subdir}/, dit/, decoder/ (drafter/ optional). "
                'Download the ACE-Music V1 Flash weights into that layout.'
            )

        # ── Timeout: unified resolver, with a backend-long default when the
        #     block AND the top-level UI value are both unset (cold load + song). ──
        if 'timeout' not in block and 'timeout' not in (req.config or {}):
            block = {**block, 'timeout': _DEFAULT_TIMEOUT}
        timeout = resolve_media_timeout(req.config, block)

        # ── Session dir: fresh temp dir; the CLI writes music.wav into it.
        #     run() owns the whole lifecycle and rmtrees it in a finally.
        #     Accepted leak: if the dispatcher dies between preflight and run()
        #     (e.g. VRAM release failure), this empty temp dir survives — bounded
        #     scratch noise; run() is the only consumer and always cleans up. ──
        session_dir = Path(tempfile.mkdtemp(prefix='acemusic_'))

        # ── Build argv (pure; never shell=True). Single-token --flag=value form
        #     for every value: --caption/--lyrics carry arbitrary text that could
        #     otherwise be misparsed as an option. --quiet keeps model logs on
        #     stderr; stdout (JSON summary) is never parsed. ──
        argv = [str(python_path), '-m', 'acemusic.generate',
                f'--models={models_path}',
                f'--target={models_path / lm_subdir}',
                f'--caption={req.prompt}',
                f'--out={session_dir}',
                '--quiet']
        for key, flag in _FLAG_KEYS.items():
            if key not in merged:
                continue
            if key == 'lyrics':
                # An empty lyric string carries no content — skip it instead of
                # passing --lyrics= which the CLI would treat as "no lyrics" anyway.
                if not isinstance(merged[key], str) or not merged[key].strip():
                    continue
            argv.append(f'{flag}={merged[key]}')
        if block.get('staged'):
            argv.append(_STAGED_FLAG)

        # ── GPU device (int, default 0); a per-call override wins. The CLI has
        #     no --device flag, so the resolved device reaches the generation
        #     subprocess as CUDA_VISIBLE_DEVICES (see run()/_run_fallback). ──
        try:
            device = int(block.get('device', 0))
        except (TypeError, ValueError):
            device = 0
        if isinstance(req.overrides, dict) and 'device' in req.overrides:
            try:
                device = int(req.overrides['device'])
            except (TypeError, ValueError):
                pass

        req.prepared = {
            'argv': argv,
            'timeout': timeout,
            'ext': fmt,
            'session_dir': str(session_dir),
            'config_name': req.config_name or '',
            'device': device,
        }

    def run(self, req: MediaRequest) -> MediaResult:
        prepared = req.prepared
        argv = prepared['argv']
        timeout = prepared['timeout']
        session_dir = Path(prepared['session_dir'])
        fmt = prepared['ext']
        env = {**os.environ, 'CUDA_VISIBLE_DEVICES': str(prepared['device'])}
        try:
            try:
                # Registered variant: the child is a group-leader Popen keyed in the
                # pool's foreground registry, so "Terminate tools" can OS-kill it
                # mid-generation (same contract as the TTS one-shot backends).
                result = run_registered_subprocess(argv, req,
                                                   timeout=timeout,
                                                   shell=False, capture_output=True,
                                                   env=env)
            except subprocess.TimeoutExpired:
                raise TimeoutError(f"ACE-Music generation timed out after {timeout}s")
            if result.returncode != 0:
                stderr = (result.stderr or b'').decode('utf-8', 'replace')
                if fmt != 'wav' and '--format' in stderr and 'unrecognized arguments' in stderr:
                    # Older CLI without --format: re-run WAV-only and transcode
                    # at the boundary instead of failing the whole generation.
                    log.info('acemusic CLI rejects --format; retrying WAV and transcoding to %s', fmt)
                    wav_argv = [t for t in argv if not t.startswith('--format=')]
                    return self._run_fallback(wav_argv, req, timeout, session_dir, fmt)
                # Tail, not head: with --quiet the child's model-load logs stream to
                # stderr first, so the actual traceback lands at the END.
                raise RuntimeError(
                    f"acemusic generation failed (exit {result.returncode}): {stderr[-300:]}"
                )
            # Exit 0 is necessary but not sufficient. The CLI writes
            # <session_dir>/<session_id>/music.<fmt> (a generated per-run session
            # subdir), so locate it by globbing the session dir rather than
            # assuming a fixed path.
            matches = sorted(session_dir.rglob(f'music.{fmt}'))
            if not matches:
                wav_matches = sorted(session_dir.rglob('music.wav'))
                if fmt != 'wav' and wav_matches:
                    # Native write produced no artifact for the chosen format but
                    # a WAV exists — transcode at the boundary instead of failing.
                    log.info('acemusic wrote no music.%s; transcoding %s to %s via ffmpeg',
                             fmt, wav_matches[0].name, fmt)
                    return self._transcode(wav_matches[0], fmt)
                raise RuntimeError(
                    f"acemusic produced no audio: no music.{fmt} under {session_dir} "
                    f"after a successful run."
                )
            audio_path = matches[0]
            audio = audio_path.read_bytes()
            if not _is_audio_bytes(audio, fmt):
                raise RuntimeError(
                    f"acemusic output is not a valid {fmt.upper()} "
                    f"(missing {_magic_hint(fmt)}): {audio_path}"
                )
            return MediaResult(data=audio, ext=fmt, meta={'bytes': len(audio)})
        finally:
            # Session dir holds the CLI's <session_id>/music.<fmt> (and any scratch
            # the CLI drops); remove the whole tree on every path, mirroring the
            # one-shot contract.
            shutil.rmtree(session_dir, ignore_errors=True)

    def _run_fallback(self, argv, req, timeout, session_dir, fmt) -> MediaResult:
        """Re-run an older (no --format) CLI WAV-only, then transcode at the boundary."""
        env = {**os.environ, 'CUDA_VISIBLE_DEVICES': str(req.prepared['device'])}
        result = run_registered_subprocess(argv, req, timeout=timeout,
                                           shell=False, capture_output=True,
                                           env=env)
        if result.returncode != 0:
            raise RuntimeError(
                f"acemusic fallback generation failed (exit {result.returncode}): "
                f"{(result.stderr or b'').decode('utf-8', 'replace')[-300:]}"
            )
        matches = sorted(session_dir.rglob('music.wav'))
        if not matches:
            raise RuntimeError(
                f"acemusic produced no audio: no music.wav under {session_dir} "
                f"after a successful fallback run."
            )
        return self._transcode(matches[0], fmt)

    @staticmethod
    def _transcode(wav_path: Path, fmt: str) -> MediaResult:
        """Boundary transcode of the ARTIFACT: keep the source sample rate;
        mp3 at 320 kbps CBR (matches the CLI's native FORMATS setting)."""
        dest = wav_path.with_suffix('.' + fmt)
        cmd = ['ffmpeg', '-y', '-loglevel', 'error', '-i', str(wav_path)]
        if fmt == 'mp3':
            cmd += ['-c:a', 'libmp3lame', '-b:a', '320k']
        cmd.append(str(dest))
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"ffmpeg transcode to {fmt} failed: "
                f"{(proc.stderr or b'').decode('utf-8', 'replace')[-300:]}"
            )
        audio = dest.read_bytes()
        if not _is_audio_bytes(audio, fmt):
            raise RuntimeError(
                f"transcoded output is not a valid {fmt.upper()}: {dest}"
            )
        return MediaResult(data=audio, ext=fmt,
                           meta={'bytes': len(audio), 'transcoded': True})
