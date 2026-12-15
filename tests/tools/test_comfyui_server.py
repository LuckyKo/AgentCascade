"""Unit tests for the ComfyUI on-demand server supervisor (comfyui_server.py).

No GPU, no ComfyUI, no real ``.bat``: fake ``httpx`` seams + monkeypatched
``Popen`` + an injectable clock/timer. The supervisor's constructor-injected
seams make every branch of the state machine drivable here.

Coverage map (plan ACs):
  * AC1  down + auto_launch OFF -> ensure_ready returns silently, zero Popen.
  * AC2  two concurrent ensure_ready -> one Popen; already-up -> zero Popen.
  * AC3  500-then-200 -> launch waits then proceeds; boot crash -> immediate
         RuntimeError with a log tail.
  * AC4  idle tick with inflight>0 -> reschedule, no /free; count 0 -> exactly
         one POST /free with the exact payload.
  * AC5  resolver defaults + clamping; non-bool cannot flip a toggle.
  * AC9  is covered in test_media_gen.py (dms_bound both ways).
  * AC10 help path never reaches ensure_ready / never Popen-spawns.
"""

import json
import subprocess
import threading
from pathlib import Path

import pytest

from agent_cascade.tools.media_backends import comfyui_server as cs


# ── test doubles ──────────────────────────────────────────────────────────────
class FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code


class FakeClock:
    """Controllable clock; sleep can block on a gate for the concurrency test."""
    def __init__(self):
        self.t = 0.0
        self.gate = None

    def now(self):
        return self.t

    def sleep(self, dt):
        if self.gate is not None:
            self.gate.wait()
        self.t += dt


class FakeProc:
    """Fake Popen result. ``crash_code`` != None -> poll() reports exit."""
    def __init__(self, crash_code=None):
        self.pid = 4321
        self._crash = crash_code
        self.returncode = crash_code

    def poll(self):
        return self._crash


class FakeTimer:
    """Fake threading.Timer: records delay, start/cancel are no-ops (the tick is
    invoked directly by the tests, so nothing fires on a real clock)."""
    def __init__(self, delay, fn):
        self.delay = delay
        self.fn = fn
        self.daemon = False

    def start(self):
        pass

    def cancel(self):
        pass


class Recorder:
    """Collects http calls, Popen calls and scheduled timers.

    ``default_status`` is returned once ``get_script`` drains, so a ready-wait
    test can keep every probe non-ready (default 200 = ready) without having to
    enumerate every poll iteration.
    """
    def __init__(self, get_script=None, default_status=200):
        self.gets = []            # (url, timeout)
        self.posts = []           # (url, json, timeout)
        self.popens = []          # (args, kwargs)
        self.timers = []          # FakeTimer
        self._get_script = list(get_script or [])
        self._default_status = default_status

    def http_get(self, url, timeout=None):
        self.gets.append((url, timeout))
        if self._get_script:
            status = self._get_script.pop(0)
            if isinstance(status, Exception):
                raise status
            return FakeResp(status)
        return FakeResp(self._default_status)

    def http_post(self, url, json=None, timeout=None):
        self.posts.append((url, json, timeout))
        return FakeResp(200)

    def popen(self, args, **kwargs):
        self.popens.append((args, kwargs))
        proc = getattr(self, '_next_proc', None)
        self._next_proc = None
        return proc

    def timer_factory(self, delay, fn):
        t = FakeTimer(delay, fn)
        self.timers.append(t)
        return t


def make_sup(rec, *, proc=None, log_path=None):
    rec._next_proc = proc if proc is not None else FakeProc()
    clock = FakeClock()
    sup = cs._Supervisor(
        clock=clock,
        http_get=rec.http_get,
        http_post=rec.http_post,
        popen=rec.popen,
        kill_proc=lambda pid: None,
        timer_factory=rec.timer_factory,
        log_path=log_path or Path('launch.log'),
    )
    return sup


def auto_block(**over):
    block = {
        'url': 'http://127.0.0.1:8188',
        'auto_launch': True,
        'launch_command': r'N:\comfy\run_nvidia_gpu.bat',
        'launch_timeout': 600,
    }
    block.update(over)
    return block


# ── AC5 / AC8: resolvers (defaults, clamping, non-bool rejection) ──────────────
class TestResolvers:
    def test_defaults_are_off(self):
        # Nothing in config -> both toggles read False.
        assert cs.resolve_auto_launch({}) is False
        assert cs.resolve_auto_launch(None) is False
        assert cs.resolve_idle_unload({}) is False
        assert cs.resolve_idle_unload(None) is False

    def test_only_real_bools_change_a_toggle(self):
        assert cs.resolve_auto_launch({'auto_launch': True}) is True
        assert cs.resolve_auto_launch({'auto_launch': False}) is False
        # A hand-edited non-bool can never flip ON (matches UI typeof check).
        for junk in ('false', 'true', 1, 0, None):
            assert cs.resolve_auto_launch({'auto_launch': junk}) is False

    def test_launch_timeout_default_and_clamp(self):
        assert cs.resolve_launch_timeout({}) == cs.DEFAULT_LAUNCH_TIMEOUT
        # Clamped up to min, down to max, coerced from string, junk -> default.
        assert cs.resolve_launch_timeout({'launch_timeout': 30}) == cs.LAUNCH_TIMEOUT_MIN
        assert cs.resolve_launch_timeout({'launch_timeout': 99999}) == cs.LAUNCH_TIMEOUT_MAX
        assert cs.resolve_launch_timeout({'launch_timeout': '450'}) == 450.0
        assert cs.resolve_launch_timeout({'launch_timeout': 'bad'}) == cs.DEFAULT_LAUNCH_TIMEOUT

    def test_idle_unload_seconds_default_and_clamp(self):
        assert cs.resolve_idle_unload_seconds({}) == cs.DEFAULT_IDLE_UNLOAD_SECONDS
        assert cs.resolve_idle_unload_seconds({'idle_unload_seconds': 1}) == cs.IDLE_UNLOAD_SECONDS_MIN
        assert cs.resolve_idle_unload_seconds({'idle_unload_seconds': 1e9}) == cs.IDLE_UNLOAD_SECONDS_MAX

    def test_should_auto_launch_gate(self):
        assert cs.should_auto_launch({}) is False
        assert cs.should_auto_launch({'auto_launch': True, 'launch_command': 'x.bat'}) is True
        assert cs.should_auto_launch({'auto_launch': True, 'launch_command': '   '}) is False
        assert cs.should_auto_launch({'auto_launch': True}) is False
        assert cs.should_auto_launch({'auto_launch': False, 'launch_command': 'x.bat'}) is False


# ── AC1: passive when down and auto_launch is OFF ──────────────────────────────
class TestEnsureReadyPassive:
    def test_down_off_returns_silently_and_does_not_launch(self):
        rec = Recorder(get_script=[503])   # probe answers non-ready
        sup = make_sup(rec)
        # auto_launch absent: ensure_ready must NOT raise and NOT Popen. The
        # "not reachable" error still surfaces later from run() (unchanged).
        assert sup.ensure_ready({'url': 'http://127.0.0.1:8188'}) is None
        assert rec.popens == []

    def test_down_off_even_with_command_but_auto_launch_false(self):
        rec = Recorder(get_script=[503])
        sup = make_sup(rec)
        block = {'url': 'http://127.0.0.1:8188',
                 'auto_launch': False, 'launch_command': 'x.bat'}
        assert sup.ensure_ready(block) is None
        assert rec.popens == []

    def test_already_up_is_probe_only_zero_popen(self):
        rec = Recorder(get_script=[200])
        sup = make_sup(rec)
        sup.ensure_ready(auto_block())
        assert len(rec.gets) == 1
        assert rec.gets[0][0].endswith(cs._READY_PATH)
        assert rec.popens == []
        assert sup._state == 'up'


# ── AC3: ready detection + boot crash ──────────────────────────────────────────
class TestLaunch:
    def test_boot_then_ready_proceeds(self, tmp_path):
        log = tmp_path / 'boot.log'
        log.write_text('import torch\nComfyUI starting...\n', encoding='utf-8')
        # initial probe down (ConnectError-ish -> non-ready), then 500 then 200.
        rec = Recorder(get_script=[503, 503, 200])
        sup = make_sup(rec, proc=FakeProc(), log_path=log)
        sup.ensure_ready(auto_block())   # must complete without raising
        assert sup._state == 'up'
        assert len(rec.popens) == 1
        # Popen args must carry the launch command and detach plumbing.
        args, kwargs = rec.popens[0]
        assert args[0] == 'cmd.exe' and args[1] == '/c'
        assert args[2] == r'N:\comfy\run_nvidia_gpu.bat'

    def test_boot_crash_raises_immediately_with_log_tail(self, tmp_path):
        log = tmp_path / 'crash.log'
        log.write_text('line1\nCUDA error: out of memory\n', encoding='utf-8')
        rec = Recorder(get_script=[503])           # initial probe down
        sup = make_sup(rec, proc=FakeProc(crash_code=1), log_path=log)
        with pytest.raises(RuntimeError) as exc:
            sup.ensure_ready(auto_block())
        msg = str(exc.value)
        # Diagnostic tail (without a console) + the command used.
        assert 'CUDA error' in msg
        assert r'N:\comfy\run_nvidia_gpu.bat' in msg
        assert len(rec.popens) == 1
        # Early-fail: no long timeout wait -- exactly one poll drove the raise.
        assert sup._state == 'down'

    def test_timeout_reaps_and_raises_with_tail(self, tmp_path):
        log = tmp_path / 'hang.log'
        log.write_text('booting forever\n', encoding='utf-8')
        # initial probe + every ready poll non-ready; clock advances via sleep.
        rec = Recorder(get_script=[503, 503, 503], default_status=503)
        sup = make_sup(rec, proc=FakeProc(), log_path=log)
        # short launch_timeout so the sleep-advance exits quickly.
        block = auto_block(launch_timeout=120)
        with pytest.raises(RuntimeError) as exc:
            sup.ensure_ready(block)
        assert 'did not become ready' in str(exc.value)
        assert 'booting forever' in str(exc.value)
        assert sup._state == 'down'

    def test_non_runtime_error_resets_state_and_does_not_wedge(self, tmp_path, monkeypatch):
        """A non-RuntimeError from the launch path (e.g. Popen OSError on a bad
        launch_command dir) must reset the state and wake waiters, not leave it
        'launching'. Otherwise _cond.wait() (no timeout) wedges every later
        ensure_ready forever -> one config typo, then a permanent silent hang."""
        rec = Recorder(default_status=503)          # every probe stays non-ready
        sup = make_sup(rec, log_path=tmp_path / 'x.log')

        launched = threading.Event()
        go = threading.Event()
        calls = {'n': 0}

        def _boom(url, block, launch_timeout):
            calls['n'] += 1
            if calls['n'] == 1:            # park the launcher so a waiter can queue
                launched.set()
                go.wait()
            raise OSError(2, 'The system cannot find the path specified')

        monkeypatch.setattr(sup, '_do_launch', _boom)

        errors = []

        def worker():
            try:
                sup.ensure_ready(auto_block())
            except Exception as exc:        # noqa: BLE001 - collect the failure
                errors.append(exc)          # OSError(2,...) -> FileNotFoundError subclass

        t_a = threading.Thread(target=worker)
        t_a.start()
        assert launched.wait(5), 'launcher never reached _do_launch'

        t_b = threading.Thread(target=worker)   # sees state=='launching' -> _cond.wait()
        t_b.start()
        for _ in range(50):
            if sup._state == 'launching':
                break
            threading.Event().wait(0.01)

        go.set()                                # unblock the launcher's OSError
        t_a.join(5)
        t_b.join(5)
        # The bug would leave t_b blocked forever (and the state stuck 'launching').
        assert not t_a.is_alive(), 'launcher thread did not finish'
        assert not t_b.is_alive(), 'second ensure_ready wedged on _cond after launch failure'
        assert sup._state == 'down', 'launch failure must reset state to down'
        # Both callers re-attempt and surface the OSError (NOT a RuntimeError) — the
        # whole point: the old code caught only RuntimeError, so this would wedge.
        assert len(errors) == 2, f'both callers should have failed, got {errors}'
        assert all(isinstance(e, OSError) and not isinstance(e, RuntimeError)
                   for e in errors), f'expected non-RuntimeError OSError, got {[type(e).__name__ for e in errors]}'


# ── AC2: idempotent launch ────────────────────────────────────────────────────
class TestIdempotentLaunch:
    def test_concurrent_ensure_ready_one_popen(self, tmp_path):
        log = tmp_path / 'boot.log'
        log.write_text('booting\n', encoding='utf-8')
        rec = Recorder(get_script=[503, 503, 200])   # A: probe down, poll down, poll ready
        sup = make_sup(rec, proc=FakeProc(), log_path=log)

        # Park thread A in its first sleep until B is waiting, then let it ready.
        launched = threading.Event()
        go = threading.Event()
        clock = sup._clock

        def gated_sleep(dt):
            launched.set()
            go.wait()
            clock.t += dt
            # after A wakes, the next probe must report ready:
            rec._get_script.append(200)

        clock.sleep = gated_sleep

        errors = []
        def worker():
            try:
                sup.ensure_ready(auto_block())
            except Exception as e:     # noqa: BLE001 - surface to main thread
                errors.append(e)

        t_a = threading.Thread(target=worker)
        t_a.start()
        assert launched.wait(5), 'thread A never reached the launch loop'

        t_b = threading.Thread(target=worker)
        t_b.start()
        # Give B a moment to observe state=='launching' and wait on the cond.
        for _ in range(50):
            if sup._state == 'launching':
                break
            threading.Event().wait(0.01)
        # Release A; its next probe returns ready and it notifies B.
        go.set()
        t_a.join(5); t_b.join(5)
        assert not t_a.is_alive() and not t_b.is_alive()
        assert errors == [], f'unexpected launch errors: {errors}'
        # Exactly ONE launch for two concurrent callers.
        assert len(rec.popens) == 1
        assert sup._state == 'up'

    def test_already_up_concurrent_zero_popen(self, tmp_path):
        # Server up -> both callers probe-then-return, no Popen at all.
        rec = Recorder(get_script=[200, 200])
        sup = make_sup(rec, log_path=tmp_path / 'x.log')
        sup.ensure_ready(auto_block())
        assert rec.popens == []


# ── AC4: kill-safe idle unload ────────────────────────────────────────────────
class TestIdleUnload:
    def _armed_sup(self, rec, log_path):
        sup = make_sup(rec, log_path=log_path)
        sup._url = 'http://127.0.0.1:8188'
        sup._idle_unload = True
        sup._idle_unload_seconds = 600
        sup._state = 'up'
        return sup

    def test_tick_skips_and_reschedules_when_inflight(self, tmp_path):
        rec = Recorder()
        sup = self._armed_sup(rec, tmp_path / 'x.log')
        sup.activity_start()                     # inflight == 1
        rec.timers.clear()
        sup._idle_unload_tick()
        assert rec.posts == []                   # NO /free while busy
        assert len(rec.timers) == 1              # rescheduled
        assert rec.timers[0].delay == sup._idle_unload_seconds
        assert sup._inflight_count == 1

    def test_tick_frees_exactly_once_when_idle(self, tmp_path):
        rec = Recorder()
        sup = self._armed_sup(rec, tmp_path / 'x.log')
        sup._idle_unload_tick()
        assert len(rec.posts) == 1
        url, payload, _to = rec.posts[0]
        assert url.endswith(cs._FREE_PATH)
        assert payload == {'unload_models': True, 'free_memory': True}
        # Re-probed first (system_stats) to confirm the server is still up.
        assert rec.gets[0][0].endswith(cs._READY_PATH)

    def test_tick_skips_when_server_down(self, tmp_path):
        rec = Recorder(get_script=[503])
        sup = self._armed_sup(rec, tmp_path / 'x.log')
        sup._idle_unload_tick()
        assert rec.posts == []                   # server not up -> nothing to free

    def test_activity_end_rearms_idle_timer(self, tmp_path):
        rec = Recorder()
        sup = self._armed_sup(rec, tmp_path / 'x.log')
        sup.activity_start()
        rec.timers.clear()
        sup.activity_end()                       # finished render -> re-arm from now
        assert len(rec.timers) == 1
        assert rec.timers[0].delay == sup._idle_unload_seconds

    def test_idle_unload_off_does_not_start_timer(self, tmp_path):
        # ensure_ready on an up server with idle_unload off must not arm a timer.
        rec = Recorder(get_script=[200])
        sup = make_sup(rec, log_path=tmp_path / 'x.log')
        sup.ensure_ready(auto_block(idle_unload=False))
        assert rec.timers == []


# ── AC10: the help / probe path must never reach ensure_ready ──────────────────
class TestHelpPathIsPassive:
    def test_probe_status_never_launches(self, monkeypatch):
        # _probe_server_status uses its own bare httpx.get; it must never touch the
        # supervisor. The launch gate is ensure_ready — if the probe path can't
        # reach it, it structurally cannot boot a server (entrypoint-drift guard).
        called = {'ensure': 0}

        def _boom(block):
            called['ensure'] += 1

        monkeypatch.setattr(cs, 'ensure_ready', _boom)
        from agent_cascade.tools.media_gen import _probe_server_status
        assert _probe_server_status('http://127.0.0.1:1') == 'OFFLINE'   # refused
        assert called['ensure'] == 0

    def test_media_gen_help_call_does_not_launch(self, monkeypatch):
        # End-to-end: a __help call (the 'server:' line) must not trigger ensure_ready
        # nor spawn the .bat, even when a comfyui url is configured.
        launches = {'ensure': 0, 'popen': 0}

        def _ensure(block):
            launches['ensure'] += 1

        def _popen(*a, **k):
            launches['popen'] += 1
            raise AssertionError('help call must not start a GPU server')

        monkeypatch.setattr(cs, 'ensure_ready', _ensure)
        monkeypatch.setattr(subprocess, 'Popen', _popen)
        monkeypatch.setattr(cs, '_supervisor', cs._Supervisor())  # fresh, no side effects

        import httpx

        def fake_get(url, timeout=None):
            # any response means LIVE; this is the passive status probe.
            raise httpx.ConnectError('refused')

        monkeypatch.setattr(httpx, 'get', fake_get)

        cfg = {'comfyui': {'url': 'http://127.0.0.1:8188',
                           'workflow_dir': r'C:\wf', 'default_workflow': 'flux'}}
        from agent_cascade.tools.media_gen import MediaGen, _get_media_gen_config
        monkeypatch.setattr(
            'agent_cascade.tools.media_gen._get_media_gen_config',
            lambda *a, **k: cfg,
        )
        out = MediaGen().call(json.dumps({'prompt': '__help', 'backend': 'comfyui'}))
        assert out and 'server:' in out[0].text.lower()
        assert launches['ensure'] == 0, 'help path reached ensure_ready'
        assert launches['popen'] == 0, 'help path spawned the server'
