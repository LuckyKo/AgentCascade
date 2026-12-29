"""Tests for the config-driven spawn/handle A/B matrix driver.

Three groups:
* Verdict-gate unit tests run the pure ``compute_verdict`` on synthetic cell
  dicts (no process spawning, fast).
* Config-validation test proves strict schema rejection.
* A Windows-only smoke test runs the real driver end-to-end, re-expressing a
  console-vs-pipe parent-stdio A/B with a stalling positive control, and asserts
  the whole chain (exit code, per-arm results, took-effect proof, unique
  artifacts) is self-consistent.
"""
import json
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools import spawn_matrix as sm  # noqa: E402


# ── helpers ──────────────────────────────────────────────────────────────────
def _cell(status, took_effect_ok=True, control=False, positive=False,
          arm_key='exp__v'):
    """Build one gate-input cell dict in the shape compute_verdict expects."""
    return {
        'status': status,
        'took_effect_ok': took_effect_ok,
        'control': control,
        'positive_control': positive,
        'arm_key': arm_key,
    }


def _valid_control_and_positive():
    """One green control cell + one stalling positive-control cell (the gate's
    validity preconditions)."""
    return [
        _cell(sm.STATUS_GREEN, control=True, arm_key='control__v'),
        _cell(sm.STATUS_STALL, positive=True, arm_key='positive__v'),
    ]


# ── (b) verdict-gate unit tests (pure function on synthetic cells) ───────────
def test_verdict_control_not_green_is_invalid():
    cells = [
        _cell(sm.STATUS_STALL, control=True, arm_key='control__v'),  # control not green
        _cell(sm.STATUS_STALL, positive=True, arm_key='positive__v'),
        _cell(sm.STATUS_GREEN, arm_key='exp__v'),
    ]
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_INVALID


def test_verdict_positive_control_green_is_invalid():
    # Detector blind: the stalling control arm failed to observe a stall.
    cells = [
        _cell(sm.STATUS_GREEN, control=True, arm_key='control__v'),
        _cell(sm.STATUS_GREEN, positive=True, arm_key='positive__v'),  # should be stall
        _cell(sm.STATUS_GREEN, arm_key='exp__v'),
    ]
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_INVALID


def test_verdict_took_effect_mismatch_is_invalid():
    cells = _valid_control_and_positive()
    cells.append(_cell(sm.STATUS_GREEN, took_effect_ok=False, arm_key='exp__v'))
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_INVALID


def test_verdict_experimental_error_is_invalid():
    cells = _valid_control_and_positive()
    cells.append(_cell(sm.STATUS_ERROR, arm_key='exp__v'))
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_INVALID


def test_verdict_mixed_experimental_is_inconclusive():
    cells = _valid_control_and_positive()
    cells.append(_cell(sm.STATUS_GREEN, arm_key='exp__v'))
    cells.append(_cell(sm.STATUS_STALL, arm_key='exp__v'))
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_INCONCLUSIVE


def test_verdict_all_green_experimental_is_not_discriminator():
    cells = _valid_control_and_positive()
    cells.append(_cell(sm.STATUS_GREEN, arm_key='exp__v'))
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_NOT_DISCRIMINATOR


def test_verdict_one_red_experimental_is_discriminator_found():
    cells = _valid_control_and_positive()
    cells.append(_cell(sm.STATUS_STALL, arm_key='red__v'))
    cells.append(_cell(sm.STATUS_GREEN, arm_key='green__v'))
    verdict = sm.compute_verdict(cells)
    assert verdict['verdict'] == sm.VERDICT_DISCRIMINATOR_FOUND
    assert verdict['red_arms'] == ['red__v']


# ── (c) config validation ────────────────────────────────────────────────────
def _arm(name, variant, **overrides):
    base = {
        'name': name, 'variant': variant,
        'grandchild': {'command': [sys.executable, '-c', "print('x')"],
                        'marker': 'x'},
    }
    base.update(overrides)
    return base


def test_validate_duplicate_name_variant_rejected(tmp_path):
    cfg = {
        'output_dir': str(tmp_path),
        'arms': [
            dict(_arm('EXP', 'v'), control=True),
            dict(_arm('EXP', 'v'), positive_control=True),  # duplicate (name, variant)
        ],
    }
    with pytest.raises(sm.ConfigError) as excinfo:
        sm.validate_config(cfg)
    assert 'duplicate' in str(excinfo.value).lower()


def test_validate_requires_one_control_and_one_positive(tmp_path):
    cfg = {
        'output_dir': str(tmp_path),
        'arms': [
            _arm('EXP', 'v'),                 # no control, no positive
            dict(_arm('EXP2', 'v'), control=True),
        ],
    }
    with pytest.raises(sm.ConfigError):
        sm.validate_config(cfg)


def test_validate_requires_experimental_arm(tmp_path):
    # Control + positive only: would otherwise report NOT_DISCRIMINATOR / exit 0
    # while discriminating nothing, so it must be rejected.
    cfg = {
        'output_dir': str(tmp_path),
        'arms': [
            dict(_arm('CTRL', 'v'), control=True),
            dict(_arm('POS', 'v'), positive_control=True),
        ],
    }
    with pytest.raises(sm.ConfigError) as excinfo:
        sm.validate_config(cfg)
    assert 'experimental' in str(excinfo.value).lower()


def test_validate_rejects_unknown_field(tmp_path):
    cfg = {
        'output_dir': str(tmp_path),
        'arms': [
            dict(_arm('EXP', 'v'), control=True, bogus_field=1),
            dict(_arm('POS', 'v'), positive_control=True,
                 grandchild={'command': [sys.executable, '-c', "print('x')"],
                             'marker': 'x', 'stall': True}),
        ],
    }
    with pytest.raises(sm.ConfigError):
        sm.validate_config(cfg)


def test_validate_child_timeout_must_be_less_than_wait(tmp_path):
    cfg = {
        'output_dir': str(tmp_path),
        'arms': [
            dict(_arm('EXP', 'v'), control=True, child_timeout=20.0, wait=10.0),
            dict(_arm('POS', 'v'), positive_control=True,
                 grandchild={'command': [sys.executable, '-c', "print('x')"],
                             'marker': 'x', 'stall': True}),
        ],
    }
    with pytest.raises(sm.ConfigError):
        sm.validate_config(cfg)


# ── (a) end-to-end smoke: console vs pipe parent stdio + stall positive control
@pytest.mark.windows_only
@pytest.mark.skipif(not sys.platform.startswith('win'),
                    reason='CREATE_NEW_CONSOLE + GetFileType are Windows-only')
def test_smoke_console_vs_pipe_matrix(tmp_path):
    """Re-expresses a console-vs-pipe parent-stdio A/B as a config and runs the
    real driver once: control(console) and experiment(pipe) must both be green
    with the took-effect probe proving console!=pipe, and the stalling positive
    control must be red (detector can see a stall)."""
    output_dir = tmp_path / 'out'
    config_path = tmp_path / 'arms.json'

    fast_command = [sys.executable, '-c',
                    "import os; print('SPAWNMATRIX_MARKER_%d' % os.getpid())"]
    stall_command = [sys.executable, '-c',
                     'import os, sys, time; '
                     "sys.stdout.write('SPAWNMATRIX_STALL_START pid=%d\\n' % os.getpid()); "
                     'sys.stdout.flush(); time.sleep(30)']

    # The two real arms share everything except how the driver holds the parent's
    # own stdout/stderr (console vs pipe).
    shared = {
        'stdin': sm.STDIN_PIPE_HELDOPEN,
        'spawn_thread': True,
        'shell': True,
        'creationflags': ['CREATE_NEW_PROCESS_GROUP'],
        'grandchild': {'command': fast_command, 'marker': 'SPAWNMATRIX_MARKER'},
    }

    arms = [
        dict(shared, name='CONTROL', variant='f2',
             parent_stdio=sm.PARENT_STDIO_CONSOLE, control=True),
        dict(shared, name='EXPERIMENT', variant='f2',
             parent_stdio=sm.PARENT_STDIO_PIPE),
        # Positive control: a grandchild that sleeps far past child_timeout so the
        # probe deterministically observes a stall (proves the detector can go red).
        {
            'name': 'POSITIVE', 'variant': 'f2',
            'parent_stdio': sm.PARENT_STDIO_CONSOLE,
            'stdin': sm.STDIN_PIPE_HELDOPEN,
            'spawn_thread': True, 'shell': True,
            'creationflags': ['CREATE_NEW_PROCESS_GROUP'],
            'positive_control': True,
            'child_timeout': 2.0,
            'grandchild': {'command': stall_command,
                           'marker': 'SPAWNMATRIX_STALL', 'stall': True},
        },
    ]
    cfg = {
        'name': 'smoke-console-vs-pipe',
        'output_dir': str(output_dir),
        'trials_per_arm': 1,
        'arms': arms,
    }
    config_path.write_text(json.dumps(cfg), encoding='utf-8')

    result = subprocess.run(
        [sys.executable, '-m', 'tools.spawn_matrix', '--config', str(config_path)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == sm.EXIT_OK, (
        'driver exited non-zero:\nstdout=%s\nstderr=%s' % (result.stdout, result.stderr))

    results_path = output_dir / 'results.json'
    assert results_path.exists()
    results = json.loads(results_path.read_text(encoding='utf-8'))

    assert results['verdict'] == sm.VERDICT_NOT_DISCRIMINATOR
    arms_out = results['arms']
    assert arms_out['CONTROL__f2']['all_green'] is True
    assert arms_out['EXPERIMENT__f2']['all_green'] is True
    assert arms_out['POSITIVE__f2']['all_stall'] is True

    # Took-effect proof: the handle manipulation reached the parent differently.
    control_tty = arms_out['CONTROL__f2']['took_effect_actual_tty_out']
    experiment_tty = arms_out['EXPERIMENT__f2']['took_effect_actual_tty_out']
    assert control_tty == [True], control_tty
    assert experiment_tty == [False], experiment_tty

    # Exactly one unique artifact per (arm, variant, trial); artifacts must never
    # overwrite each other, so 3 arms x 1 trial => 3 distinct trial JSON files.
    trial_artifacts = sorted(p.name for p in output_dir.glob('*.json')
                             if p.name != 'results.json')
    assert len(trial_artifacts) == 3, trial_artifacts
    assert trial_artifacts == [
        'CONTROL__f2__t01.json',
        'EXPERIMENT__f2__t01.json',
        'POSITIVE__f2__t01.json',
    ]
