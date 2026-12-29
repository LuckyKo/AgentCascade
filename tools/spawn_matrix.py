"""Spawn / handle A/B matrix driver (diagnostic harness).

Purpose
-------
A reusable, config-driven scaffold for "vary ONE OS handle or spawn flag, run N
trials per arm, and PROVE the variable actually took effect". It replaces the
throwaway per-investigation spawners that were re-derived from scratch each time:
the same background-daemon-thread spawner, stdout/stderr drain threads, structured
``KEY=value`` stdout parsing, and summary-JSON assembly kept being rewritten, and
the subtle controls (a per-trial self-report that shows a manipulation silently
fell back to a default, a positive-control arm proving the detector can go RED,
artifact filenames that are unique per arm, and a verdict gate computed from ALL
cells rather than one arm) were rediscovered instead of inherited.

It is diagnostic-only: it touches no production code and reads/writes no
production config. Run it as::

    python -m tools.spawn_matrix --config arms.json [--role driver]

Roles (dispatched by ``--role``)
--------------------------------
* ``driver`` (default): reads the config, runs every arm for N trials, writes one
  JSON artifact per trial and a ``results.json`` summary, computes the verdict
  gate, and exits with a code (see below).
* ``parent``: the level being *measured* — it self-reports its own stdin/stdout/
  stderr handle types (isatty + Win32 GetFileType), then spawns the probe. This is
  the process whose stdio is varied by the config. Spawned as
  ``<python> -m tools.spawn_matrix --role parent --spec <spec>``.
* ``probe``: one level below the parent (reached through a ``cmd.exe`` layer when
  the arm sets ``shell`` true). It spawns the configured grandchild via
  ``Popen(...).communicate(timeout)`` and, on a stall, runs best-effort inline
  forensics (``py-spy dump`` + ``wmic`` thread/CPU-time) while the grandchild is
  still stuck, then holds it briefly before killing. It is the "does the
  grandchild actually start" observation.
* ``wrapper``: only used for ``parent_stdio=pipe`` arms. It is the "server" level
  that holds the parent's own stdout/stderr as anonymous PIPEs drained by
  concurrent threads and forwards the lines upward, so the parent below sees
  non-tty pipe handles. The driver spawns ``--role wrapper`` for pipe arms and
  ``--role parent`` directly (with a real console) for console arms.

The chain per trial is therefore::

    driver  ->  (console arm: directly | pipe arm: wrapper)
                -> parent   [self-reports handle types; spawns probe]
                     -> [cmd.exe when shell] -> probe   [spawns grandchild]
                                                -> grandchild   [the observed command]

Config schema
-------------
Top-level keys (all optional except ``output_dir`` and ``arms``):

``name``
    Free-form experiment name, recorded in ``results.json``.
``output_dir``
    Directory for artifacts (created if absent). One JSON per trial lives here.
``trials_per_arm``
    Number of trials per arm (default 1). Overridable with the ``--trials`` flag
    (which must be >= 1; ``--trials 0`` is rejected rather than silently ignored).
``defaults``
    A dict of per-arm defaults; each arm's explicit field wins over the default,
    which wins over the built-in default below.
``arms``
    List of arm objects. Allowed per-arm fields (built-in default in parens):
    ``name`` (required, str), ``variant`` (required, str),
    ``control`` (False), ``positive_control`` (False),
    ``parent_stdio`` ("console" | "pipe"),
    ``stdin`` ("pipe_heldopen" | "inherit" | "devnull"),
    ``spawn_thread`` (False), ``shell`` (False),
    ``creationflags`` (list of ``subprocess`` flag NAMES, e.g.
    ["CREATE_NEW_PROCESS_GROUP"]), ``start_new_session`` (False),
    ``wait`` (parent->probe wait, seconds),
    ``child_timeout`` (probe->grandchild communicate timeout, seconds),
    ``grandchild``: { ``command`` (list of str), ``marker`` (str),
    ``stall`` (False), ``extra_args`` (list of str) }. When ``stall`` is true and
    ``command`` is omitted, a built-in long-sleeping interpreter command is used
    (the positive control).

Hard validation rules: unknown keys anywhere are rejected; ``name``/``variant``
are required strings; the ``(name, variant)`` pair is the artifact key and must be
unique across arms; exactly one arm may set ``control`` true; at least one arm
must set ``positive_control`` true; at least one arm must be experimental (neither
``control`` nor ``positive_control``), otherwise the run would report success while
discriminating nothing; an arm may not be both control and
positive_control; ``child_timeout`` must be strictly less than ``wait``; the
grandchild must give a ``marker`` and either a ``command`` or ``stall`` true; and
every ``creationflags`` name must be a real ``subprocess`` attribute. Any
violation exits with code 2.

Took-effect self-proof
----------------------
Each ``parent`` reports ``isatty()`` for stdin/stdout/stderr and the Win32 handle
type (``GetFileType``: 1=disk, 2=char/console, 3=pipe; -1 off-Windows) into its
report. The expected shape depends on the arm's ``parent_stdio``:

``console`` -> stdout/stderr tty True and handle type 2 (char)
``pipe``    -> stdout/stderr tty False and handle type 3 (pipe, Windows)

A trial whose reported handle types do not match this expectation fails the
took-effect gate: a manipulation that silently fell back to a default is visible
rather than mistaken for a real result. ``stdin`` is reported for completeness but
is not part of the gate.

Verdict gate (computed from ALL cells)
--------------------------------------
``compute_verdict`` classifies every trial GREEN (marker seen, clean exit), STALL
(grandchild stalled) or ERROR (errored / missing report), then:

* INVALID if any trial errored/missing, OR any took-effect probe mismatched, OR
  the control arm is not all-green, OR the positive_control arm is not all-stall
  (the detector is blind).
* Otherwise each experimental arm is GREEN (all trials) / RED (all stall) / MIXED
  (neither). Overall: DISCRIMINATOR_FOUND (lists RED arms) if any experimental
  arm is RED, NOT_DISCRIMINATOR if all experimental arms are GREEN, and
  INCONCLUSIVE if any experimental arm is MIXED.

Exit codes
----------
``0``  the gate is VALID (control green, detector red, took-effect ok) — whatever
       the experimental verdict (NOT_DISCRIMINATOR or DISCRIMINATOR_FOUND).
``1``  INVALID or INCONCLUSIVE (the run itself could not be trusted).
``2``  config error or artifact-collision precondition.

Platform
--------
The console-vs-pipe handle distinction and ``creationflags`` are Windows-specific;
the tool is intended for Windows (the BUG_0746-style question it answers is a
Windows stdio-inheritance one). ``GetFileType`` returns -1 off-Windows and the
took-effect gate then checks only ``isatty()``.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

# ── defaults / constants ───────────────────────────────────────────────────
# Tunable knobs are config-driven; these are the built-in fallbacks and the
# fixed harness overhead bounds. Documented so tests import them instead of
# hard-coding.
DEFAULT_PARENT_WAIT = 18.0       # parent's wait for the probe (seconds)
DEFAULT_CHILD_TIMEOUT = 10.0     # probe's communicate timeout on the grandchild (seconds)
SPAWN_PUBLISH_TIMEOUT = 30.0     # max wait for a background-thread Popen to publish (seconds)
DRAIN_JOIN_TIMEOUT = 5.0         # drain-thread join bound after the wait (seconds)
GC_HOLD_SECONDS = 1.0            # hold a stalled grandchild, for an external attach (seconds)
FORENSICS_TIMEOUT = 8.0          # per-forensics-tool subprocess timeout (seconds)
DRIVER_TRIAL_MARGIN = 20.0       # slack added to wait+publish for the outer trial wait (seconds)
SPAWN_POLL_INTERVAL = 0.05       # poll cadence while waiting for a thread-spawned Popen (seconds)
PYSPY_TIMEOUT = FORENSICS_TIMEOUT
WMIC_TIMEOUT = FORENSICS_TIMEOUT
BUILTIN_STALL_SECONDS = 120.0    # built-in stalling grandchild sleep (far beyond child_timeout)
TRIALS_PER_ARM_DEFAULT = 1

# Win32 GetFileType codes used by the took-effect expectations (console=>CHAR, pipe=>PIPE).
FILE_TYPE_CHAR = 2
FILE_TYPE_PIPE = 3

# Windows utf-8 console code-page prefix, applied only when an arm spawns the
# probe with shell=True, to reproduce the production command shape.
WINDOWS_UTF8_PREFIX = 'chcp 65001 > nul 2>&1 & '

# Verdict / status / role / exit-code vocabularies (single source of truth).
STATUS_GREEN = 'green'
STATUS_STALL = 'stall'
STATUS_ERROR = 'error'

VERDICT_INVALID = 'INVALID'
VERDICT_DISCRIMINATOR_FOUND = 'DISCRIMINATOR_FOUND'
VERDICT_NOT_DISCRIMINATOR = 'NOT_DISCRIMINATOR'
VERDICT_INCONCLUSIVE = 'INCONCLUSIVE'

EXIT_OK = 0
EXIT_GATE_FAIL = 1
EXIT_CONFIG_ERROR = 2

ROLE_DRIVER = 'driver'
ROLE_PARENT = 'parent'
ROLE_PROBE = 'probe'
ROLE_WRAPPER = 'wrapper'
VALID_ROLES = (ROLE_DRIVER, ROLE_PARENT, ROLE_PROBE, ROLE_WRAPPER)

PARENT_STDIO_CONSOLE = 'console'
PARENT_STDIO_PIPE = 'pipe'
VALID_PARENT_STDIO = (PARENT_STDIO_CONSOLE, PARENT_STDIO_PIPE)

STDIN_PIPE_HELDOPEN = 'pipe_heldopen'
STDIN_INHERIT = 'inherit'
STDIN_DEVNULL = 'devnull'
VALID_STDIN = (STDIN_PIPE_HELDOPEN, STDIN_INHERIT, STDIN_DEVNULL)

# Structured stdout tags, one per level, parsed by the level above.
TAG_SELFREPORT = 'SM_SELFREPORT'
TAG_CHILD = 'SM_CHILD_'
TAG_LEVEL = 'SM_'

_IS_WINDOWS = (os.name == 'nt')

# Paths, resolved from the module location so the harness is independent of cwd.
_MODULE_FILE = os.path.abspath(__file__)
_PACKAGE_DIR = os.path.dirname(_MODULE_FILE)              # .../tools
_REPO_ROOT = os.path.dirname(_PACKAGE_DIR)                 # repo root

# Config vocabulary for strict validation.
_TOP_LEVEL_KEYS = frozenset({'name', 'output_dir', 'trials_per_arm', 'defaults', 'arms'})
_ARM_KEYS = frozenset({
    'name', 'variant', 'control', 'positive_control', 'parent_stdio', 'stdin',
    'spawn_thread', 'shell', 'creationflags', 'start_new_session', 'wait',
    'child_timeout', 'grandchild',
})
_GRANDCHILD_KEYS = frozenset({'command', 'marker', 'stall', 'extra_args'})


class ConfigError(Exception):
    """Raised for any invalid matrix config or an unmet run precondition."""


# ── handle self-report helpers ──────────────────────────────────────────────
def file_type(fileno: int) -> int:
    """Win32 ``GetFileType`` on a C runtime fileno.

    Returns 1=disk, 2=char/console, 3=pipe, 0=unknown on Windows; -1 off-Windows
    or when the call fails, so a caller can distinguish "not a Windows handle
    type" from a real code.
    """
    if not _IS_WINDOWS:
        return -1
    try:
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(fileno)
        return int(ctypes.windll.kernel32.GetFileType(ctypes.c_void_p(handle)))
    except Exception:  # noqa: BLE001
        return -1


def isatty(stream) -> bool:
    """``stream.isatty()`` guarded against broken-pipe / closed-stream errors."""
    try:
        return bool(stream.isatty())
    except Exception:  # noqa: BLE001
        return False


def selfreport() -> dict:
    """Snapshot this process's own stdin/stdout/stderr handle types."""
    return {
        'pid': os.getpid(),
        'tty_in': isatty(sys.stdin),
        'tty_out': isatty(sys.stdout),
        'tty_err': isatty(sys.stderr),
        'ftype_in': file_type(0),
        'ftype_out': file_type(1),
        'ftype_err': file_type(2),
    }


def took_expectation(parent_stdio: str) -> dict:
    """Expected stdout/stderr handle types for an arm's parent_stdio mode.

    Off-Windows, the Win32 handle-type expectations are dropped (they would be
    -1 regardless) and only the tty flags are checked.
    """
    if parent_stdio == PARENT_STDIO_CONSOLE:
        expected = {'tty_out': True, 'tty_err': True}
        if _IS_WINDOWS:
            expected['ftype_out'] = FILE_TYPE_CHAR
            expected['ftype_err'] = FILE_TYPE_CHAR
    else:  # PARENT_STDIO_PIPE
        expected = {'tty_out': False, 'tty_err': False}
        if _IS_WINDOWS:
            expected['ftype_out'] = FILE_TYPE_PIPE
            expected['ftype_err'] = FILE_TYPE_PIPE
    return expected


def check_took_effect(report_selfreport: dict, parent_stdio: str) -> dict:
    """Compare a reported handle snapshot against the expected parent_stdio shape.

    Returns ``{"ok": bool, "expected": {...}, "actual": {...}, "reason": str}``.
    A report missing the snapshot fails with an explanatory reason.
    """
    expected = took_expectation(parent_stdio)
    if not isinstance(report_selfreport, dict):
        return {'ok': False, 'expected': expected, 'actual': {},
                'reason': 'no self-report available'}
    actual = {k: report_selfreport.get(k) for k in expected}
    mismatches = [f"{k}={actual.get(k)} expected {v}"
                  for k, v in expected.items() if actual.get(k) != v]
    ok = not mismatches
    return {'ok': ok, 'expected': expected, 'actual': actual,
            'reason': 'match' if ok else '; '.join(mismatches)}


# ── verdict gate (pure) ────────────────────────────────────────────────────
def compute_verdict(trials: list) -> dict:
    """Classify a run from its per-trial cells. Pure — no IO, unit-testable.

    ``trials`` is a list of dicts, each with:
      * ``control`` (bool) / ``positive_control`` (bool) — arm role flags
      * ``status`` — one of STATUS_GREEN / STATUS_STALL / STATUS_ERROR
      * ``took_effect_ok`` (bool) — whether the handle probe matched expectation
      * ``arm_key`` (str) — ``"<name>__<variant>"``, used to group experimental arms

    Returns ``{"verdict", "red_arms", "reasons"}``.
    """
    reasons: list = []
    if not trials:
        return {'verdict': VERDICT_INVALID, 'red_arms': [],
                'reasons': ['no trials were produced']}

    controls = [t for t in trials if t.get('control')]
    positives = [t for t in trials if t.get('positive_control')]
    experimental = [t for t in trials
                    if not t.get('control') and not t.get('positive_control')]

    # Hard INVALID conditions, evaluated across ALL cells (the two defects this
    # harness exists to avoid: a verdict that ignored control, and a gate that
    # let one cell decide).
    errored = [t for t in trials if t.get('status') == STATUS_ERROR]
    if errored:
        reasons.append(f"{len(errored)} trial(s) errored or missing report")
    te_bad = [t for t in trials if not t.get('took_effect_ok', False)]
    if te_bad:
        reasons.append(f"{len(te_bad)} trial(s) took-effect probe mismatch")
    if not controls:
        reasons.append('no control arm')
    else:
        non_green = sum(1 for t in controls if t.get('status') != STATUS_GREEN)
        if non_green:
            reasons.append(
                f"control arm not all-green ({non_green}/{len(controls)} non-green)")
    if not positives:
        reasons.append('no positive_control arm')
    else:
        non_stall = sum(1 for t in positives if t.get('status') != STATUS_STALL)
        if non_stall:
            reasons.append(
                f"positive_control arm not all-stall (detector blind: "
                f"{non_stall}/{len(positives)} non-stall)")

    if reasons:
        return {'verdict': VERDICT_INVALID, 'red_arms': [], 'reasons': reasons}

    # Gate is valid: classify experimental arms.
    if not experimental:
        return {'verdict': VERDICT_NOT_DISCRIMINATOR, 'red_arms': [],
                'reasons': ['no experimental arms to discriminate']}

    arms: dict = {}
    for t in experimental:
        arms.setdefault(t.get('arm_key', '?'), []).append(t)

    red_arms: list = []
    mixed = False
    for key, cells in arms.items():
        if all(c.get('status') == STATUS_STALL for c in cells):
            red_arms.append(key)
        elif all(c.get('status') == STATUS_GREEN for c in cells):
            continue
        else:
            mixed = True

    if red_arms:
        return {'verdict': VERDICT_DISCRIMINATOR_FOUND, 'red_arms': sorted(red_arms),
                'reasons': [f"{len(red_arms)} experimental arm(s) deterministically RED"]}
    if mixed:
        return {'verdict': VERDICT_INCONCLUSIVE, 'red_arms': [],
                'reasons': ['at least one experimental arm produced MIXED results']}
    return {'verdict': VERDICT_NOT_DISCRIMINATOR, 'red_arms': [],
            'reasons': ['all experimental arms GREEN']}


# ── config loading / validation ────────────────────────────────────────────
def _require_keys(obj: dict, allowed: frozenset, where: str) -> None:
    unknown = set(obj) - allowed
    if unknown:
        raise ConfigError(f"{where}: unknown field(s): {sorted(unknown)}")


def _as_bool(value, where: str, name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(f"{where}: {name} must be a bool, got {type(value).__name__}")


def _as_float(value, where: str, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{where}: {name} must be a number, got a bool")
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: {name} must be a number, got {value!r}")
    if out <= 0:
        raise ConfigError(f"{where}: {name} must be > 0, got {out}")
    return out


def _as_str_list(value, where: str, name: str) -> list:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where}: {name} must be a list of strings, got {value!r}")
    return list(value)


def _resolve_creationflags(flag_names: list, where: str) -> int:
    """Resolve documented subprocess flag NAMES to their OR'd integer value.

    Windows-only creation flags may be absent on other platforms; a requested
    name that is not a real ``subprocess`` attribute is a config error so a typo
    never quietly runs the wrong experiment.
    """
    mask = 0
    for name in flag_names:
        if not hasattr(subprocess, name):
            raise ConfigError(
                f"{where}: unknown creationflags name {name!r} "
                f"(not a subprocess attribute; Windows creation flags require a "
                f"Windows host)")
        value = getattr(subprocess, name)
        if not isinstance(value, int):
            raise ConfigError(f"{where}: {name!r} is not an integer flag")
        mask |= value
    return mask


def validate_config(cfg: dict) -> dict:
    """Validate a raw config dict and return a normalized, resolved config.

    Raises ConfigError on any violation. The returned dict has a resolved
    ``arms`` list (each arm fully defaulted and typed) plus ``output_dir`` and
    ``trials_per_arm``.
    """
    if not isinstance(cfg, dict):
        raise ConfigError('config must be a JSON object')
    _require_keys(cfg, _TOP_LEVEL_KEYS, 'config')

    if 'output_dir' not in cfg or not isinstance(cfg['output_dir'], str) or not cfg['output_dir']:
        raise ConfigError('config: output_dir is required (non-empty string)')

    name = cfg.get('name', 'unnamed')
    if not isinstance(name, str):
        raise ConfigError('config: name must be a string')

    trials_per_arm = cfg.get('trials_per_arm', TRIALS_PER_ARM_DEFAULT)
    trials_per_arm = int(_as_float(trials_per_arm, 'config', 'trials_per_arm'))
    if trials_per_arm < 1:
        raise ConfigError('config: trials_per_arm must be >= 1')

    defaults = cfg.get('defaults', {})
    if not isinstance(defaults, dict):
        raise ConfigError('config: defaults must be an object')
    _require_keys(defaults, _ARM_KEYS, 'config.defaults')

    arms_raw = cfg.get('arms')
    if not isinstance(arms_raw, list) or not arms_raw:
        raise ConfigError('config: arms must be a non-empty list')

    resolved_arms: list = []
    seen_keys: set = set()
    control_count = 0
    positive_count = 0

    for index, arm in enumerate(arms_raw):
        where = f"arms[{index}]"
        if not isinstance(arm, dict):
            raise ConfigError(f"{where}: must be an object")
        _require_keys(arm, _ARM_KEYS, where)

        merged = dict(defaults)
        merged.update(arm)

        for req in ('name', 'variant'):
            if req not in merged or not isinstance(merged[req], str) or not merged[req]:
                raise ConfigError(f"{where}: {req} is required (non-empty string)")

        name_val = merged['name']
        variant_val = merged['variant']
        pair = (name_val, variant_val)
        if pair in seen_keys:
            raise ConfigError(
                f"{where}: duplicate (name, variant) pair {pair!r}; the pair is the "
                f"unique artifact key")
        seen_keys.add(pair)

        control = _as_bool(merged.get('control', False), where, 'control')
        positive = _as_bool(merged.get('positive_control', False), where, 'positive_control')
        if control and positive:
            raise ConfigError(f"{where}: an arm may not be both control and positive_control")
        if control:
            control_count += 1
        if positive:
            positive_count += 1

        parent_stdio = merged.get('parent_stdio', PARENT_STDIO_CONSOLE)
        if parent_stdio not in VALID_PARENT_STDIO:
            raise ConfigError(f"{where}: parent_stdio must be one of {list(VALID_PARENT_STDIO)}")

        stdin_mode = merged.get('stdin', STDIN_PIPE_HELDOPEN)
        if stdin_mode not in VALID_STDIN:
            raise ConfigError(f"{where}: stdin must be one of {list(VALID_STDIN)}")

        spawn_thread = _as_bool(merged.get('spawn_thread', False), where, 'spawn_thread')
        shell = _as_bool(merged.get('shell', False), where, 'shell')
        start_new_session = _as_bool(merged.get('start_new_session', False), where, 'start_new_session')

        creationflag_names = _as_str_list(merged.get('creationflags', []), where, 'creationflags')
        creationflag_mask = _resolve_creationflags(creationflag_names, where)

        child_timeout = _as_float(merged.get('child_timeout', DEFAULT_CHILD_TIMEOUT), where, 'child_timeout')
        wait = _as_float(merged.get('wait', DEFAULT_PARENT_WAIT), where, 'wait')
        if child_timeout >= wait:
            raise ConfigError(
                f"{where}: child_timeout ({child_timeout}) must be < wait ({wait}) "
                f"so the probe returns (and does forensics) before the parent times out")

        grandchild = merged.get('grandchild')
        if not isinstance(grandchild, dict):
            raise ConfigError(f"{where}: grandchild is required and must be an object")
        _require_keys(grandchild, _GRANDCHILD_KEYS, f"{where}.grandchild")

        gc_marker = grandchild.get('marker')
        if not isinstance(gc_marker, str) or not gc_marker:
            raise ConfigError(f"{where}.grandchild: marker is required (non-empty string)")
        gc_stall = _as_bool(grandchild.get('stall', False), f"{where}.grandchild", 'stall')
        gc_command = grandchild.get('command')
        gc_extra = _as_str_list(grandchild.get('extra_args', []), f"{where}.grandchild", 'extra_args')
        if gc_command is not None:
            gc_command = _as_str_list(gc_command, f"{where}.grandchild", 'command')
        if gc_command is None and not gc_stall:
            raise ConfigError(
                f"{where}.grandchild: command is required unless stall is true")

        resolved_arms.append({
            'name': name_val,
            'variant': variant_val,
            'control': control,
            'positive_control': positive,
            'parent_stdio': parent_stdio,
            'stdin': stdin_mode,
            'spawn_thread': spawn_thread,
            'shell': shell,
            'creationflags': creationflag_names,
            'creationflags_mask': creationflag_mask,
            'start_new_session': start_new_session,
            'wait': wait,
            'child_timeout': child_timeout,
            'grandchild': {
                'command': gc_command,
                'marker': gc_marker,
                'stall': gc_stall,
                'extra_args': gc_extra,
            },
        })

    if control_count != 1:
        raise ConfigError(
            f"config: exactly one control arm required, found {control_count}")
    if positive_count < 1:
        raise ConfigError('config: at least one positive_control arm required')
    experimental_count = sum(
        1 for arm in resolved_arms
        if not arm['control'] and not arm['positive_control'])
    if experimental_count < 1:
        raise ConfigError(
            'config: at least one experimental arm (neither control nor '
            'positive_control) required; a run with only controls would report '
            'success while discriminating nothing')

    return {
        'name': name,
        'output_dir': cfg['output_dir'],
        'trials_per_arm': trials_per_arm,
        'arms': resolved_arms,
    }


# ── structured stdout helpers ──────────────────────────────────────────────
def emit(line: str) -> None:
    """Write one line to stdout, best-effort (the chain may hold a full pipe)."""
    try:
        sys.stdout.write(line + '\n')
        sys.stdout.flush()
    except Exception:  # noqa: BLE001
        pass


def parse_tags(lines: list, prefix: str) -> dict:
    """Parse ``prefix...=value`` lines into a dict of lists (first-wins callers use [0])."""
    fields: dict = {}
    for line in lines:
        if line.startswith(prefix) and '=' in line:
            key, _, value = line[len(prefix):].partition('=')
            key = key.strip()
            fields.setdefault(key, []).append(value.strip())
    return fields


def first(fields: dict, key: str, default=None):
    """First parsed value for ``key`` or ``default``."""
    values = fields.get(key)
    return values[0] if values else default


def read_json(path: str):
    """Read a JSON file, returning None when it is absent or unreadable."""
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except Exception:  # noqa: BLE001
        return None


def write_json(path: str, payload) -> None:
    """Write a JSON file atomically-enough for this harness (write then close)."""
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2)


def _drain(stream, sink: list, lock: threading.Lock) -> None:
    """Read ``stream`` line by line into ``sink`` (mirrors drain_pipe_lines)."""
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            with lock:
                sink.append(line.rstrip('\n').rstrip('\r'))
    except Exception:  # noqa: BLE001
        pass


def _env() -> dict:
    """Child environment: unbuffered, utf-8 IO."""
    env = os.environ.copy()
    env['PYTHONUNBUFFERED'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    return env


# ── probe role ──────────────────────────────────────────────────────────────
def _pyspy(pid: int) -> None:
    """Best-effort ``py-spy dump`` of a stalled pid; emitted inline via emit()."""
    exe_candidates = [os.environ.get('SPAWN_MATRIX_PYSPY', 'py-spy'), 'py-spy']
    for exe in exe_candidates:
        try:
            result = subprocess.run(
                [exe, 'dump', '--pid', str(pid)],
                capture_output=True, timeout=PYSPY_TIMEOUT, text=True,
                encoding='utf-8', errors='replace',
            )
            text = (result.stdout or '') + (result.stderr or '')
            for line in text.splitlines():
                emit(TAG_CHILD + 'PYSPY=' + line)
            if text.strip():
                break
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            emit(TAG_CHILD + 'PYSPY_ERR=' + repr(exc))
            break


def _wmic(pid: int) -> None:
    """Best-effort ``wmic`` thread/CPU-time snapshot of a stalled pid; emitted inline."""
    try:
        result = subprocess.run(
            ['wmic', 'process', 'where', f"ProcessId={pid}", 'get',
             'ProcessId,ThreadCount,UserModeTime,KernelModeTime', '/format:list'],
            capture_output=True, timeout=WMIC_TIMEOUT, text=True,
            encoding='utf-8', errors='replace',
        )
        for line in (result.stdout or '').splitlines():
            line = line.strip()
            if line:
                emit(TAG_CHILD + 'WMIC=' + line)
    except Exception as exc:  # noqa: BLE001
        emit(TAG_CHILD + 'WMIC_ERR=' + repr(exc))


def _build_grandchild_command(spec_grandchild: dict) -> list:
    """Concrete argv for the grandchild, substituting the built-in stall command."""
    command = spec_grandchild.get('command')
    if not command:
        # Positive control: start (so stdout shows we reached bytecode), then
        # block long past the child_timeout so the probe observes a stall.
        command = [sys.executable, '-c',
                   'import sys, os, time; '
                   "sys.stdout.write('BUILTIN_STALL_START pid=%d\\n' % os.getpid()); "
                   'sys.stdout.flush(); '
                   f"time.sleep({BUILTIN_STALL_SECONDS})"]
    return list(command) + list(spec_grandchild.get('extra_args') or [])


def run_probe(spec: dict) -> int:
    """Spawn the configured grandchild and report whether it produced its marker.

    On a communicate timeout, captures py-spy/wmic forensics while the grandchild
    is still stalled, holds briefly, then kills. Writes structured lines the parent
    parses.
    """
    grandchild_spec = spec['grandchild']
    marker = grandchild_spec['marker']
    child_timeout = float(spec['child_timeout'])

    try:
        emit(TAG_CHILD + 'STDIN=tty=%s' % isatty(sys.stdin))
    except Exception as exc:  # noqa: BLE001
        emit(TAG_CHILD + 'STDIN=ERR:' + repr(exc))

    argv = _build_grandchild_command(grandchild_spec)
    gc = None
    try:
        # No stdin= : the grandchild inherits this probe's stdin, which arrived
        # through the parent's chosen stdin mode -> the variable under test.
        gc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace',
        )
    except Exception as exc:  # noqa: BLE001
        emit(TAG_CHILD + 'RESULT=ERROR:' + repr(exc))
        return 1

    try:
        out, err = gc.communicate(timeout=child_timeout)
        emit(TAG_CHILD + 'GC_PID=%d' % gc.pid)
        emit(TAG_CHILD + 'GRANDCHILD_RC=%d' % (gc.returncode,))
        emit(TAG_CHILD + 'MARKER_SEEN=%s' % ('True' if marker in (out or '') else 'False'))
        for line in (out or '').splitlines():
            if marker in line or line.startswith('BUILTIN_STALL_START'):
                emit(TAG_CHILD + 'GC_OUT=' + line)
        emit(TAG_CHILD + 'RESULT=OK')
        return 0
    except subprocess.TimeoutExpired:
        emit(TAG_CHILD + 'GC_PID=%d' % gc.pid)
        emit(TAG_CHILD + 'GRANDCHILD_RC=timeout')
        emit(TAG_CHILD + 'MARKER_SEEN=False')
        emit(TAG_CHILD + 'STALL=TRUE pid=%d' % gc.pid)
        _pyspy(gc.pid)
        _wmic(gc.pid)
        try:
            time.sleep(GC_HOLD_SECONDS)
            gc.kill()
        except Exception:  # noqa: BLE001
            pass
        emit(TAG_CHILD + 'RESULT=TIMEOUT')
        return 0


# ── parent role ──────────────────────────────────────────────────────────────
def _publish_popen(spawn_kwargs: dict, timeout: float):
    """Start ``subprocess.Popen`` on a background daemon thread, mirror real async spawn.

    Returns the Popen object, or raises RuntimeError on spawn failure / timeout.
    """
    result: dict = {}

    def _do_spawn():
        try:
            result['proc'] = subprocess.Popen(**spawn_kwargs)
        except Exception as exc:  # noqa: BLE001
            result['error'] = exc

    thread = threading.Thread(target=_do_spawn, daemon=True, name='spawn_matrix_spawn')
    thread.start()
    deadline = time.time() + timeout
    while 'proc' not in result and 'error' not in result:
        if time.time() >= deadline:
            raise RuntimeError('spawn publish timeout')
        time.sleep(SPAWN_POLL_INTERVAL)
    if 'error' in result:
        raise RuntimeError('spawn failed: %r' % (result['error'],))
    return result['proc']


def _probe_spawn_kwargs(spec: dict) -> tuple:
    """Build the Popen argv/kwargs the parent uses to reach the probe."""
    probe_argv = [sys.executable, '-m', 'tools.spawn_matrix',
                  '--role', ROLE_PROBE, '--spec', spec['spec_path']]
    if spec['shell']:
        inner = '"%s" -m tools.spawn_matrix --role %s --spec "%s"' % (
            sys.executable, ROLE_PROBE, spec['spec_path'])
        command = WINDOWS_UTF8_PREFIX + inner
    else:
        command = probe_argv

    stdin_mode = spec['stdin']
    if stdin_mode == STDIN_PIPE_HELDOPEN:
        stdin = subprocess.PIPE
    elif stdin_mode == STDIN_DEVNULL:
        stdin = subprocess.DEVNULL
    else:  # STDIN_INHERIT: omit stdin -> probe inherits the parent's stdin
        stdin = None

    kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'text': True,
        'encoding': 'utf-8',
        'errors': 'replace',
        'env': _env(),
        'shell': spec['shell'],
    }
    if stdin is not None:
        kwargs['stdin'] = stdin
    if _IS_WINDOWS and spec.get('creationflags_mask'):
        kwargs['creationflags'] = spec['creationflags_mask']
    if spec.get('start_new_session'):
        kwargs['start_new_session'] = True
    return command, kwargs


def run_parent(spec: dict) -> int:
    """Report this process's handle types, then spawn the probe and aggregate its result.

    The parent writes a report JSON to ``spec['parent_report_path']``; that file is
    the authoritative channel (the console arm's stdout is a detached console the
    driver cannot read).
    """
    snapshot = selfreport()
    emit(TAG_SELFREPORT +
         ' tty_out=%s tty_err=%s tty_in=%s ftype_out=%d ftype_err=%d ftype_in=%d pid=%d' % (
             snapshot['tty_out'], snapshot['tty_err'], snapshot['tty_in'],
             snapshot['ftype_out'], snapshot['ftype_err'], snapshot['ftype_in'],
             snapshot['pid']))

    report: dict = {'selfreport': snapshot}
    command, kwargs = _probe_spawn_kwargs(spec)

    try:
        if spec['spawn_thread']:
            proc = _publish_popen({'args': command, **kwargs}, SPAWN_PUBLISH_TIMEOUT)
        else:
            proc = subprocess.Popen(command, **kwargs)
    except Exception as exc:  # noqa: BLE001
        report.update({'error': 'spawn:%r' % (exc,), 'probe_result': 'ERROR'})
        write_json(spec['parent_report_path'], report)
        emit(TAG_LEVEL + 'RESULT=ERROR:spawn')
        return 3

    emit(TAG_LEVEL + 'CHILD_PID=%d' % proc.pid)

    out, err = [], []
    lock_o, lock_e = threading.Lock(), threading.Lock()
    t_out = threading.Thread(target=_drain, args=(proc.stdout, out, lock_o),
                             daemon=True, name='spawn_matrix_out')
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err, lock_e),
                             daemon=True, name='spawn_matrix_err')
    t_out.start()
    t_err.start()

    result = 'OK'
    t0 = time.monotonic()
    try:
        proc.wait(timeout=spec['wait'])  # stdin deliberately left open (like the real spawn)
    except subprocess.TimeoutExpired:
        result = 'TIMEOUT'
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    elapsed = time.monotonic() - t0

    t_out.join(timeout=DRAIN_JOIN_TIMEOUT)
    t_err.join(timeout=DRAIN_JOIN_TIMEOUT)

    child = parse_tags(out, TAG_CHILD)
    report.update({
        'probe_result': result,
        'probe_pid': proc.pid,
        'probe_stdin': first(child, 'STDIN', '?'),
        'marker_seen': first(child, 'MARKER_SEEN', 'False') == 'True',
        'stall': 'STALL' in child,
        'grandchild_rc': first(child, 'GRANDCHILD_RC', '?'),
        'probe_elapsed': round(elapsed, 2),
        'child_stdout': out,
        'child_stderr': err,
    })
    write_json(spec['parent_report_path'], report)
    emit(TAG_LEVEL + 'RESULT=%s' % result)
    emit(TAG_LEVEL + 'ELAPSED=%.2f' % elapsed)
    return 0


# ── wrapper role ────────────────────────────────────────────────────────────
def run_wrapper(spec: dict) -> int:
    """Spawn the parent holding its stdout/stderr as PIPEs drained by threads.

    This makes the parent below observe non-tty pipe handles (the ``pipe`` arm).
    Lines are forwarded to this wrapper's own stdout so the driver can also parse
    them; the parent's report file remains authoritative.
    """
    command = [sys.executable, '-m', 'tools.spawn_matrix', '--role', ROLE_PARENT,
               '--spec', spec['spec_path']]
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='replace',
    )
    out, err = [], []
    lock_o, lock_e = threading.Lock(), threading.Lock()
    t_out = threading.Thread(target=_drain, args=(proc.stdout, out, lock_o),
                             daemon=True, name='wrap_out')
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err, lock_e),
                             daemon=True, name='wrap_err')
    t_out.start()
    t_err.start()

    wrap_timeout = spec['wait'] + SPAWN_PUBLISH_TIMEOUT + DRIVER_TRIAL_MARGIN
    rc = None
    try:
        rc = proc.wait(timeout=wrap_timeout)
    except subprocess.TimeoutExpired:
        rc = 'timeout'
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    t_out.join(timeout=DRAIN_JOIN_TIMEOUT)
    t_err.join(timeout=DRAIN_JOIN_TIMEOUT)

    # Forward the captured chain only after the drains finish, so we never iterate
    # a list a thread is still appending to. The parent's report file is the
    # authoritative channel; this is diagnostic passthrough for the driver.
    for line in out:
        emit(line)
    for line in err:
        emit(TAG_LEVEL + 'WRAP_ERR| ' + line)
    emit(TAG_LEVEL + 'WRAP_RC=%s' % (rc,))
    return 0 if rc == 0 else 1


# ── driver role ──────────────────────────────────────────────────────────────
def _trial_artifact_name(arm: dict, trial: int) -> str:
    return '%s__%s__t%02d.json' % (arm['name'], arm['variant'], trial)


def _artifact_status(report, arm: dict) -> tuple:
    """Map a parent report to a gate status (STATUS_*). Returns (status, reason)."""
    if not isinstance(report, dict):
        return STATUS_ERROR, 'missing parent report'
    if report.get('error'):
        return STATUS_ERROR, 'parent error: %s' % report['error']
    if report.get('stall'):
        return STATUS_STALL, 'grandchild stall observed'
    if report.get('marker_seen') and report.get('probe_result') == 'OK':
        return STATUS_GREEN, 'marker seen, clean probe'
    return STATUS_ERROR, 'no marker and no stall'


def _run_one_trial(arm: dict, trial: int, spec: dict, spec_path: str,
                   artifact_path: str) -> dict:
    """Run one trial of one arm, write its artifact, return the gate cell."""
    if os.path.exists(artifact_path):
        raise ConfigError(
            f"artifact already exists, refusing to overwrite evidence: {artifact_path}")

    env = _env()
    t0 = time.monotonic()
    lines: list = []
    driver_rc = None

    if arm['parent_stdio'] == PARENT_STDIO_PIPE:
        proc = subprocess.Popen(
            [sys.executable, '-m', 'tools.spawn_matrix', '--role', ROLE_WRAPPER,
             '--spec', spec_path],
            cwd=_REPO_ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace',
        )
        lock = threading.Lock()
        t_out = threading.Thread(target=_drain, args=(proc.stdout, lines, lock), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, lines, lock), daemon=True)
        t_out.start()
        t_err.start()
        outer_timeout = arm['wait'] + SPAWN_PUBLISH_TIMEOUT + DRIVER_TRIAL_MARGIN
        try:
            driver_rc = proc.wait(timeout=outer_timeout)
        except subprocess.TimeoutExpired:
            driver_rc = 'timeout'
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        t_out.join(timeout=DRAIN_JOIN_TIMEOUT)
        t_err.join(timeout=DRAIN_JOIN_TIMEOUT)
    else:
        console_kwargs = {}
        if _IS_WINDOWS:
            console_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0)
        proc = subprocess.Popen(
            [sys.executable, '-m', 'tools.spawn_matrix', '--role', ROLE_PARENT,
             '--spec', spec_path],
            cwd=_REPO_ROOT, env=env,
            **console_kwargs,
        )
        outer_timeout = arm['wait'] + SPAWN_PUBLISH_TIMEOUT + DRIVER_TRIAL_MARGIN
        try:
            driver_rc = proc.wait(timeout=outer_timeout)
        except subprocess.TimeoutExpired:
            driver_rc = 'timeout'
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    driver_elapsed = time.monotonic() - t0
    report = read_json(spec['parent_report_path'])
    selfreport = report.get('selfreport') if isinstance(report, dict) else None
    status, reason = _artifact_status(report, arm)
    took = check_took_effect(selfreport, arm['parent_stdio'])

    artifact = {
        'arm': arm['name'],
        'variant': arm['variant'],
        'trial': trial,
        'control': arm['control'],
        'positive_control': arm['positive_control'],
        'parent_stdio': arm['parent_stdio'],
        'stdin': arm['stdin'],
        'shell': arm['shell'],
        'spawn_thread': arm['spawn_thread'],
        'creationflags': arm['creationflags'],
        'start_new_session': arm['start_new_session'],
        'marker': arm['grandchild']['marker'],
        'child_timeout': arm['child_timeout'],
        'wait': arm['wait'],
        'status': status,
        'status_reason': reason,
        'took_effect': took,
        'selfreport': selfreport,
        'marker_seen': bool(report.get('marker_seen')) if isinstance(report, dict) else False,
        'stall': bool(report.get('stall')) if isinstance(report, dict) else False,
        'probe_result': report.get('probe_result') if isinstance(report, dict) else None,
        'grandchild_rc': report.get('grandchild_rc') if isinstance(report, dict) else None,
        'probe_elapsed': report.get('probe_elapsed') if isinstance(report, dict) else None,
        'driver_elapsed': round(driver_elapsed, 2),
        'driver_rc': driver_rc,
        'child_stdout': report.get('child_stdout') if isinstance(report, dict) else None,
        'child_stderr': report.get('child_stderr') if isinstance(report, dict) else None,
        # Diagnostic passthrough: the wrapper-layer stdout/stderr we drained to
        # avoid a pipe deadlock. Free evidence for wrapper-level failures.
        'wrapper_lines': lines,
    }
    write_json(artifact_path, artifact)

    return {
        'arm_key': '%s__%s' % (arm['name'], arm['variant']),
        'name': arm['name'], 'variant': arm['variant'], 'trial': trial,
        'control': arm['control'], 'positive_control': arm['positive_control'],
        'status': status, 'status_reason': reason,
        'took_effect_ok': took['ok'],
        'took_effect_reason': took['reason'],
        'tty_out': selfreport.get('tty_out') if isinstance(selfreport, dict) else None,
        'driver_elapsed': round(driver_elapsed, 2),
        'artifact_path': artifact_path,
    }


def _summarize_arm(arm: dict, cells: list, artifacts: list) -> dict:
    green = sum(1 for c in cells if c['status'] == STATUS_GREEN)
    stall = sum(1 for c in cells if c['status'] == STATUS_STALL)
    error = sum(1 for c in cells if c['status'] == STATUS_ERROR)
    # Preserve first-seen order (booleans sort cleanly; None would break a plain sort).
    tty_out_values: list = []
    for c in cells:
        value = c.get('tty_out')
        if value not in tty_out_values:
            tty_out_values.append(value)
    return {
        'name': arm['name'],
        'variant': arm['variant'],
        'parent_stdio': arm['parent_stdio'],
        'stdin': arm['stdin'],
        'shell': arm['shell'],
        'spawn_thread': arm['spawn_thread'],
        'creationflags': arm['creationflags'],
        'start_new_session': arm['start_new_session'],
        'control': arm['control'],
        'positive_control': arm['positive_control'],
        'marker': arm['grandchild']['marker'],
        'wait': arm['wait'],
        'child_timeout': arm['child_timeout'],
        'n': len(cells),
        'green': green, 'stall': stall, 'error': error,
        'all_green': len(cells) > 0 and green == len(cells),
        'all_stall': len(cells) > 0 and stall == len(cells),
        'took_effect_ok': all(c['took_effect_ok'] for c in cells),
        'took_effect_expected_tty_out': took_expectation(arm['parent_stdio']).get('tty_out'),
        'took_effect_actual_tty_out': tty_out_values,
        'artifacts': artifacts,
    }


def run_driver(config: dict, trials_override=None) -> int:
    """Run the whole matrix: every arm x N trials, then the verdict gate."""
    output_dir = config['output_dir']
    os.makedirs(output_dir, exist_ok=True)
    if trials_override is not None:
        if trials_override < 1:
            raise ConfigError('trials must be >= 1')
        trials_per_arm = trials_override
    else:
        trials_per_arm = config['trials_per_arm']

    emit('=== spawn_matrix: %s ===' % config['name'])
    emit('output_dir=%s trials_per_arm=%d arms=%d platform=%s' % (
        output_dir, trials_per_arm, len(config['arms']), os.name))

    cells: list = []
    per_arm_cells: dict = {}
    per_arm_artifacts: dict = {}
    t_all = time.monotonic()

    with tempfile.TemporaryDirectory(prefix='spawn_matrix_') as tmp:
        for arm in config['arms']:
            arm_key = '%s__%s' % (arm['name'], arm['variant'])
            per_arm_cells[arm_key] = []
            per_arm_artifacts[arm_key] = []
            for trial in range(1, trials_per_arm + 1):
                artifact_path = os.path.join(output_dir, _trial_artifact_name(arm, trial))
                spec_path = os.path.join(tmp, '%s__t%02d_spec.json' % (arm_key, trial))
                report_path = os.path.join(tmp, '%s__t%02d_report.json' % (arm_key, trial))
                spec = {
                    'spec_path': spec_path,
                    'parent_report_path': report_path,
                    'arm': arm_key,
                    'parent_stdio': arm['parent_stdio'],
                    'stdin': arm['stdin'],
                    'shell': arm['shell'],
                    'creationflags_mask': arm['creationflags_mask'],
                    'start_new_session': arm['start_new_session'],
                    'spawn_thread': arm['spawn_thread'],
                    'wait': arm['wait'],
                    'child_timeout': arm['child_timeout'],
                    'grandchild': arm['grandchild'],
                }
                write_json(spec_path, spec)
                try:
                    cell = _run_one_trial(arm, trial, spec, spec_path, artifact_path)
                except ConfigError as exc:
                    emit('ABORT: %s' % exc)
                    return EXIT_CONFIG_ERROR
                per_arm_cells[arm_key].append(cell)
                per_arm_artifacts[arm_key].append(artifact_path)
                cells.append(cell)
                emit('trial %-24s t%-2d status=%-6s tty_out=%s elapsed=%.2fs reason=%s' % (
                    arm_key, trial, cell['status'], cell['tty_out'],
                    cell['driver_elapsed'], cell['status_reason']))

    arms_summary = {}
    for arm in config['arms']:
        arm_key = '%s__%s' % (arm['name'], arm['variant'])
        arms_summary[arm_key] = _summarize_arm(
            arm, per_arm_cells[arm_key], per_arm_artifacts[arm_key])

    verdict = compute_verdict(cells)
    total_elapsed = time.monotonic() - t_all
    valid = verdict['verdict'] in (VERDICT_NOT_DISCRIMINATOR, VERDICT_DISCRIMINATOR_FOUND)
    exit_code = EXIT_OK if valid else EXIT_GATE_FAIL

    results = {
        'config_name': config['name'],
        'platform': os.name,
        'python': sys.version,
        'trials_per_arm': trials_per_arm,
        'total_elapsed': round(total_elapsed, 1),
        'arms': arms_summary,
        'verdict': verdict['verdict'],
        'verdict_details': verdict,
        'exit_code': exit_code,
        'artifacts': [c['artifact_path'] for c in cells],
    }
    results_path = os.path.join(output_dir, 'results.json')
    write_json(results_path, results)

    emit('=== SUMMARY ===')
    for arm_key, summary in arms_summary.items():
        emit('%-24s n=%d green=%d stall=%d error=%d took_effect_ok=%s tty_out=%s' % (
            arm_key, summary['n'], summary['green'], summary['stall'],
            summary['error'], summary['took_effect_ok'],
            summary['took_effect_actual_tty_out']))
    emit('VERDICT=%s %s' % (verdict['verdict'], '; '.join(verdict['reasons'])))
    if verdict['red_arms']:
        emit('RED_ARMS=%s' % ', '.join(verdict['red_arms']))
    emit('TOTAL_ELAPSED=%.1fs' % total_elapsed)
    emit('RESULTS_FILE=%s' % results_path)
    return exit_code


# ── CLI ──────────────────────────────────────────────────────────────────────
def _load_spec(path: str) -> dict:
    spec = read_json(path)
    if not isinstance(spec, dict):
        raise ConfigError('spec file unreadable or not an object: %s' % path)
    return spec


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='tools.spawn_matrix',
        description='Config-driven spawn/handle A/B matrix driver (diagnostic).',
    )
    parser.add_argument('--config', help='Path to the arms JSON config (driver role).')
    parser.add_argument('--role', choices=list(VALID_ROLES), default=ROLE_DRIVER,
                       help='Which level of the chain to run (default: driver).')
    parser.add_argument('--spec', help='Resolved per-trial spec JSON (parent/wrapper/probe).')
    parser.add_argument('--trials', type=int, default=None,
                       help='Override trials_per_arm (driver role).')
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.role == ROLE_DRIVER:
            if not args.config:
                raise ConfigError('driver role requires --config')
            raw = read_json(args.config)
            if not isinstance(raw, dict):
                raise ConfigError('config file unreadable or not an object: %s' % args.config)
            config = validate_config(raw)
            return run_driver(config, trials_override=args.trials)

        if not args.spec:
            raise ConfigError('%s role requires --spec' % args.role)
        spec = _load_spec(args.spec)
        if args.role == ROLE_PARENT:
            return run_parent(spec)
        if args.role == ROLE_WRAPPER:
            return run_wrapper(spec)
        return run_probe(spec)
    except ConfigError as exc:
        emit('CONFIG_ERROR: %s' % exc)
        return EXIT_CONFIG_ERROR


if __name__ == '__main__':
    sys.exit(main())
