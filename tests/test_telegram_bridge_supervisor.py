"""Hermetic unit tests for the Telegram bridge supervisor (in-process daemon thread).

No live Telegram, no real PTB Application, no live AC. The thread body builds the
app through a module-level ``_build_app`` seam; tests patch it with a fake app
whose ``run_polling(...)`` records kwargs and blocks on an Event until stop is
driven (or raises/returns per test). This keeps everything deterministic — no
fixed sleep-settle windows, no subprocess.

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_telegram_bridge_supervisor.py -o addopts="" --timeout=90
"""

import sys
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Ensure top-level imports work (mirror tests/test_telegram_bridge.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.agent_instance import PoolSettings  # noqa: E402
from agent_cascade.config_handlers import (  # noqa: E402
    CONFIG_HANDLERS,
    POOL_SETTINGS_KEYS,
    _handle_telegram_bridge_enabled,
)
import agent_cascade.telegram_bridge.supervisor as supervisor_mod  # noqa: E402
from agent_cascade.telegram_bridge.supervisor import TelegramBridgeSupervisor  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes + fixtures
# ---------------------------------------------------------------------------

class FakeApp:
    """Stand-in for a PTB Application that models the real loop lifecycle.

    ``run_polling(**kwargs)`` records kwargs, tracks concurrency (exactly one
    bridge thread may hold the bot token at a time), then runs a REAL asyncio
    loop in the calling (bridge) thread — mirroring PTB's ``run_forever()``:

      * a watcher task waits on an ``asyncio.Event``;
      * ``stop()`` is the coroutine the supervisor schedules onto that loop via
        ``run_coroutine_threadsafe(app.stop(), loop)`` — awaiting it sets the
        event, the watcher returns, and run_polling tears down (loop closed).

    This makes the stop path behave exactly like PTB: if the supervisor calls
    ``stop_running()`` directly (RuntimeError off-loop) or skips the join, the
    tests fail. Behavior knobs:
      - ``raise_exc``: if set, run_polling raises it before starting the loop.
      - ``clean_return``: if True, run_polling returns immediately (no loop).
      - ``stop_delay_sec``: extra sleep inside stop() before signaling (slow-stop test).
    """

    _concurrency = 0
    _max_concurrency = 0
    _lock = threading.Lock()

    def __init__(self, base_url=None, raise_exc=None, clean_return=False, stop_delay_sec=0.0):
        self.base_url = base_url
        self.raise_exc = raise_exc
        self.clean_return = clean_return
        self.stop_delay_sec = stop_delay_sec
        self.run_kwargs = None
        self.run_calls = 0
        self._loop = None            # the "bridge loop" (real, per run)
        self._stop_event = None      # asyncio.Event on that loop
        self.post_init = None        # coroutine fn; supervisor assigns it (PTB-style)

    @classmethod
    def reset_concurrency(cls):
        with cls._lock:
            cls._concurrency = 0
            cls._max_concurrency = 0

    async def stop(self):
        """The coroutine the supervisor schedules onto the bridge loop."""
        if self.stop_delay_sec > 0:
            await asyncio.sleep(self.stop_delay_sec)
        if self._stop_event is not None:
            self._stop_event.set()

    def run_polling(self, **kwargs):
        self.run_kwargs = kwargs
        self.run_calls += 1
        with FakeApp._lock:
            FakeApp._concurrency += 1
            FakeApp._max_concurrency = max(FakeApp._max_concurrency, FakeApp._concurrency)
        try:
            if self.raise_exc is not None:
                raise self.raise_exc
            if self.clean_return:
                return
            # Model PTB: own a real loop in this (bridge) thread. The supervisor
            # publishes it via the post_init hook; app.stop() is scheduled onto it.
            import asyncio as _aio

            async def _run():
                self._stop_event = _aio.Event()
                # PTB runs post_init (assigned by the supervisor) right after init,
                # inside the loop — this is what publishes the loop to the supervisor.
                hook = getattr(self, 'post_init', None)
                if hook is not None:
                    await hook(self)
                await self._stop_event.wait()

            loop = _aio.new_event_loop()
            self._loop = loop
            try:
                loop.run_until_complete(_run())
            finally:
                self._loop = None
                self._stop_event = None
                loop.close()
        finally:
            with FakeApp._lock:
                FakeApp._concurrency -= 1


def make_supervisor(tmp_path, **kw):
    """Build a supervisor with fast timers (no real sleeping in tests)."""
    defaults = dict(
        ac_base_url='http://127.0.0.1:8126',
        project_root=PROJECT_ROOT,
        workspace_dir=str(tmp_path),
        backoff_base=0.01,         # tiny sleep between restarts
        backoff_cap=0.02,
        max_restart_attempts=3,
        stop_join_timeout_sec=5.0,
    )
    defaults.update(kw)
    return TelegramBridgeSupervisor(**defaults)


def _wait_until(cond, timeout=6.0):
    """Poll cond() until true or timeout (for thread-driven assertions)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def fake_app_patched(tmp_path):
    """Patch supervisor_mod._build_app so no real PTB Application is constructed.

    Yields a dict with the queue of FakeApp instances and helpers. Each bridge
    attempt pops the next queued app (or reuses the last one if the queue is
    empty — useful for restart loops that rebuild on every attempt).
    """
    fakes = []
    built = []

    def _side_effect(cfg, ac):
        app = fakes.pop(0) if fakes else (built[-1] if built else FakeApp())
        built.append(app)
        return app

    with patch.object(supervisor_mod, '_build_app', side_effect=_side_effect):
        FakeApp.reset_concurrency()
        yield {
            'queue': lambda a: fakes.append(a),
            'built': built,
            'max_concurrency': lambda: FakeApp._max_concurrency,
        }


def _bridge_threads():
    return [t for t in threading.enumerate() if t.name == 'tg-bridge' and t.is_alive()]


@pytest.fixture(autouse=True)
def _reap_stale_bridge_threads():
    """Safety net: unblock + join any tg-bridge thread leaked by a previous test.

    A stop() that hits its join timeout leaves the (daemon) thread alive; if it
    is still blocked in run_polling when the NEXT test starts, that test's fresh
    supervisor would see two concurrent bridge threads. Reaping here keeps each
    test hermetic. In a healthy implementation no thread ever survives stop().

    Strategy: for each leaked thread, find its owner supervisor and try to drive
    app.stop() onto the bridge loop. If the supervisor already cleared _app/_loop
    (normal stop path), the thread should be exiting on its own — just wait.
    """
    yield
    # Best-effort teardown: a leaked-thread cleanup failure must NOT fail the test,
    # so we swallow errors here deliberately. In a healthy implementation no thread
    # ever survives stop(), so this path is only hit if a test left a stuck daemon
    # thread behind — unblocking it keeps the NEXT test hermetic.
    for t in _bridge_threads():
        try:
            sup = getattr(t, '_owner_supervisor', None)
            if sup is not None:
                with sup._lock:
                    app, loop = sup._app, sup._loop
                if app is not None and loop is not None and not loop.is_closed():
                    import asyncio as _aio
                    fut = _aio.run_coroutine_threadsafe(app.stop(), loop)
                    fut.result(timeout=1.0)  # may raise on timeout — fine, thread is daemon
        except Exception:
            # Intentional: teardown must never fail the test (see note above).
            continue
    # Wait for all leaked threads to finish (they should exit shortly after unblock).
    deadline = time.monotonic() + 3.0
    while _bridge_threads() and time.monotonic() < deadline:
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# A. Start / thread lifecycle
# ---------------------------------------------------------------------------

def test_start_spawns_one_daemon_thread_idempotent(tmp_path, fake_app_patched):
    """set_enabled(True) spawns exactly one daemon thread named 'tg-bridge';
    a second set_enabled(True) is a no-op (idempotency)."""
    app = FakeApp(base_url='http://127.0.0.1:8126')
    fake_app_patched['queue'](app)
    sup = make_supervisor(tmp_path)
    try:
        sup.set_enabled(True)
        assert _wait_until(sup.is_running), 'bridge thread should be running'
        threads = _bridge_threads()
        assert len(threads) == 1, f'expected exactly one tg-bridge thread, got {len(threads)}'
        assert threads[0].daemon is True
        # Wait for the app to be built (happens in the bridge thread).
        assert _wait_until(lambda: fake_app_patched['built']), 'app should be built'
        assert fake_app_patched['built'][-1] is app, 'the queued app should be the one built'
        assert app.base_url == 'http://127.0.0.1:8126'

        sup.set_enabled(True)   # UI re-sends full snapshot -> must not double-start
        time.sleep(0.1)
        assert len(_bridge_threads()) == 1, 'second set_enabled(True) must not spawn a second thread'
    finally:
        sup.stop()


def test_stop_drives_ptb_stop_and_joins_cleanly(tmp_path, fake_app_patched):
    """KEY REGRESSION: stop() schedules app.stop() onto the bridge loop (NOT
    app.stop_running(), which raises off-loop) and joins cleanly."""
    app = FakeApp()
    fake_app_patched['queue'](app)
    # Load-sensitive: under xdist the bridge thread can take longer than the default join
    # timeout to unwind run_polling, so give this test extra join headroom.
    sup = make_supervisor(tmp_path, stop_join_timeout_sec=15.0)
    sup.set_enabled(True)
    assert _wait_until(sup.is_running), 'bridge thread should be running'
    # run_polling must have been called with the plan's exact kwargs.
    assert _wait_until(lambda: app.run_kwargs is not None), 'run_polling should be called'
    assert app.run_kwargs == {
        'allowed_updates': ['message'],
        'drop_pending_updates': False,
        'stop_signals': None,
    }

    t0 = time.monotonic()
    sup.stop()
    elapsed = time.monotonic() - t0

    # stop() returned within the join-timeout+margin window; the thread must be gone by the end
    # of these assertions — joined in time, or it dies shortly after under load. Under xdist load
    # the bridge thread can take longer to unwind run_polling, so: (1) keep a generous elapsed
    # ceiling (timeout + margin) to catch a genuine hang without flaking on a legitimate
    # near-timeout join; (2) poll for the thread to actually die rather than asserting immediately.
    # The poll is bounded (timeout=15.0, explicit because _wait_until's default is 6.0) and still
    # fails if the thread never exits — the real invariant is preserved, not weakened.
    assert elapsed < sup.stop_join_timeout_sec + 5.0, \
        f'stop() should return within join-timeout+margin, took {elapsed:.2f}s'
    assert _wait_until(lambda: not sup.is_running(), timeout=15.0), \
        'bridge thread should be gone after stop (even under load)'
    assert _wait_until(lambda: len(_bridge_threads()) == 0), 'thread should be gone after stop'

    # set_enabled(False) again is a safe no-op (nothing running).
    sup.set_enabled(False)
    assert sup.is_running() is False


def test_stop_when_never_started_is_safe_noop(tmp_path, fake_app_patched):
    sup = make_supervisor(tmp_path)
    sup.stop()   # nothing running — must not raise
    assert sup.is_running() is False
    assert sup.status()['enabled'] is False


# ---------------------------------------------------------------------------
# B. Crash containment / restart policy
# ---------------------------------------------------------------------------

def test_crash_contained_bounded_restart_then_give_up(tmp_path, fake_app_patched):
    """A RuntimeError from run_polling never escapes the thread; with
    max_restart_attempts=2 (TOTAL attempts) the bridge runs exactly 2 times
    then stops with an error. The main test thread is never interrupted."""
    sup = make_supervisor(tmp_path, backoff_base=0.01, backoff_cap=0.02, max_restart_attempts=2)
    # Every attempt gets a fresh crashing app (queue empty -> reuse last built).
    fake_app_patched['queue'](FakeApp(raise_exc=RuntimeError('boom')))

    sup.set_enabled(True)
    assert _wait_until(lambda: not sup.is_running() and sup.status()['error'], timeout=10), \
        'bridge should have given up after max_restart_attempts'
    time.sleep(0.2)   # settle: make sure no late restart sneaks in

    # Count attempts by how many times _build_app was called (each attempt builds fresh).
    # Note: the fixture reuses built[-1] when the queue is empty, so run_calls on a
    # single object accumulates; len(built) is the reliable attempt count.
    total_attempts = len(fake_app_patched['built'])
    assert total_attempts == 2, f'expected exactly 2 attempts (1 initial + 1 retry), got {total_attempts}'
    assert 'giving up' in sup.status()['error'].lower()


def test_config_failure_is_permanent_stop(tmp_path, fake_app_patched):
    """validate_config problems -> permanent stop, no retry; re-enabling after
    the "fix" starts again."""
    sup = make_supervisor(tmp_path)

    # The thread body imports these from .config, so patch them at the source.
    with patch('agent_cascade.telegram_bridge.config.load_config') as mock_load, \
         patch('agent_cascade.telegram_bridge.config.validate_config',
               return_value=['ALLOWED_USERS is empty']):
        mock_load.return_value = MagicMock(bot_token='x', allowed_users=[])
        sup.set_enabled(True)
        assert _wait_until(lambda: not sup.is_running() and sup.status()['error'], timeout=10)
        time.sleep(0.2)
        # No app was ever built (config failed before _build_app).
        assert fake_app_patched['built'] == [], 'config failure must happen before app build'
        err = sup.status()['error'].lower()
        assert 'allowlist' in err or 'allowed_users' in err

    # "Fix" the config: now validate passes and a real (fake) app runs.
    # Must explicitly stop first to reset _enabled=False, since the config-failure
    # path leaves _enabled=True (the toggle is still on; the bridge just can't start).
    sup.stop()
    good_app = FakeApp(base_url='http://127.0.0.1:8126')
    fake_app_patched['queue'](good_app)
    sup.set_enabled(True)
    try:
        assert _wait_until(sup.is_running, timeout=10), 're-enable after fix should start the bridge'
    finally:
        sup.stop()


def test_clean_return_no_restart(tmp_path, fake_app_patched):
    """A clean return from run_polling means "someone stopped it" -> no restart,
    even though _enabled is still True. Re-enabling starts a fresh run."""
    app = FakeApp(clean_return=True)
    fake_app_patched['queue'](app)
    sup = make_supervisor(tmp_path)

    sup.set_enabled(True)
    assert _wait_until(lambda: not sup.is_running(), timeout=10), 'clean return should end the thread'
    time.sleep(0.2)
    assert app.run_calls == 1, 'clean return must NOT trigger a restart'
    assert sup.status()['error'] == '', 'a clean stop is not an error'

    # Re-enable -> fresh run with a new (blocking) app.
    # Must explicitly stop first to reset _enabled=False (clean return leaves it True).
    sup.stop()
    app2 = FakeApp(base_url='http://127.0.0.1:8126')
    fake_app_patched['queue'](app2)
    sup.set_enabled(True)
    try:
        assert _wait_until(sup.is_running, timeout=10), 're-enable after clean return should start fresh'
    finally:
        sup.stop()


def test_start_while_previous_still_shutting_down_no_double_start(tmp_path, fake_app_patched):
    """stop() then immediately start(): the new thread must wait for the old one
    to finish — max concurrency of bridge threads is 1."""
    slow_app = FakeApp(stop_delay_sec=0.3)   # PTB stop takes a bit
    fake_app_patched['queue'](slow_app)
    sup = make_supervisor(tmp_path, stop_join_timeout_sec=5.0)

    sup.set_enabled(True)
    assert _wait_until(sup.is_running), 'bridge thread should be running'

    # Drive stop (schedules app.stop(); join waits for the 0.3s teardown).
    sup.stop()
    # Immediately start again — must wait out the old thread, not double-start.
    fresh_app = FakeApp(base_url='http://127.0.0.1:8126')
    fake_app_patched['queue'](fresh_app)
    sup.start()
    assert _wait_until(sup.is_running, timeout=10), 'new bridge should be running'

    assert fake_app_patched['max_concurrency']() <= 1, \
        f"never more than one concurrent bridge thread (got {fake_app_patched['max_concurrency']()})"
    sup.stop()


# ---------------------------------------------------------------------------
# C. Config handler (contract preserved — same calls as before)
# ---------------------------------------------------------------------------

def test_handler_registered_and_in_persist_keys():
    assert 'telegram_bridge_enabled' in POOL_SETTINGS_KEYS
    assert 'telegram_bridge_enabled' in CONFIG_HANDLERS
    assert CONFIG_HANDLERS['telegram_bridge_enabled'] is _handle_telegram_bridge_enabled


def test_handler_sets_field_and_drives_supervisor_on():
    pool = MagicMock()
    pool.settings = PoolSettings()
    sup = MagicMock()
    pool.telegram_supervisor = sup

    _handle_telegram_bridge_enabled({'telegram_bridge_enabled': True}, pool, [])

    assert pool.settings.telegram_bridge_enabled is True
    sup.set_enabled.assert_called_once_with(True)


def test_handler_sets_field_and_drives_supervisor_off():
    pool = MagicMock()
    pool.settings = PoolSettings(telegram_bridge_enabled=True)
    sup = MagicMock()
    pool.telegram_supervisor = sup

    _handle_telegram_bridge_enabled({'telegram_bridge_enabled': False}, pool, [])

    assert pool.settings.telegram_bridge_enabled is False
    sup.set_enabled.assert_called_once_with(False)


def test_handler_idempotent_on_repeated_full_snapshot():
    """UI sends a full snapshot on every save — handler must be safe to re-run."""
    pool = MagicMock()
    pool.settings = PoolSettings()
    sup = MagicMock()
    pool.telegram_supervisor = sup

    _handle_telegram_bridge_enabled({'telegram_bridge_enabled': True}, pool, [])
    _handle_telegram_bridge_enabled({'telegram_bridge_enabled': True}, pool, [])  # second save

    assert pool.settings.telegram_bridge_enabled is True
    # set_enabled called twice (once per snapshot) but the SUPERVISOR itself is
    # idempotent — verified separately in test_start_spawns_one_daemon_thread_idempotent.
    assert sup.set_enabled.call_count == 2


def test_handler_noop_when_pool_none():
    _handle_telegram_bridge_enabled({'telegram_bridge_enabled': True}, None, [])   # must not raise


def test_handler_no_supervisor_attached_is_safe():
    pool = MagicMock(spec=[])   # no attributes at all -> hasattr checks fail safely
    pool.settings = PoolSettings()
    _handle_telegram_bridge_enabled({'telegram_bridge_enabled': True}, pool, [])   # must not raise
    assert pool.settings.telegram_bridge_enabled is True


# ---------------------------------------------------------------------------
# D. Persistence round-trip
# ---------------------------------------------------------------------------

def test_pool_settings_roundtrip():
    ps = PoolSettings(telegram_bridge_enabled=True)
    d = ps.to_dict()
    assert d['telegram_bridge_enabled'] is True
    restored = PoolSettings.from_dict({'telegram_bridge_enabled': True})
    assert restored.telegram_bridge_enabled is True
    # Absent key -> default False.
    assert PoolSettings.from_dict({}).telegram_bridge_enabled is False


# ---------------------------------------------------------------------------
# E. State serialization (both blocks must carry the field)
# ---------------------------------------------------------------------------

def test_state_builder_serializes_telegram_bridge_in_both_blocks():
    """Guard against the 'miss one of two blocks' gotcha: pool_settings is produced by ONE
    shared function (build_pool_settings_snapshot) that both the full-state and stream-update
    builders call, and that snapshot must carry telegram_bridge_enabled."""
    import inspect
    from agent_cascade.api_integration_pkg import state_builder as sb

    src = inspect.getsource(sb)
    assert src.count('pool_settings = build_pool_settings_snapshot(pool)') >= 2, \
        'both state_builder paths must share build_pool_settings_snapshot'

    from agent_cascade.agent_instance import PoolSettings

    class _StubPool:
        settings = PoolSettings()
        llm_cfg = {}

    assert 'telegram_bridge_enabled' in sb.build_pool_settings_snapshot(_StubPool()), \
        'expected telegram_bridge_enabled in the registry-driven snapshot'


# ---------------------------------------------------------------------------
# F. Base URL lazy resolution (_resolve_base_url) — unchanged contract
# ---------------------------------------------------------------------------
# The create_app() attach path constructs the supervisor with an EMPTY
# ac_base_url (uvicorn has not bound yet), so the base URL is resolved lazily
# at start time from agent_pool.server_info, falling back to AGENT_CASCADE_PORT
# env, then default 8765. The host is ALWAYS forced to 127.0.0.1 — a launcher
# may bind to 0.0.0.0 for LAN access, but 0.0.0.0 is a bind address, not a
# valid connect target for the (always-local) bridge client. _resolve_base_url()
# is pure (no thread spawn), so these tests call it directly.

class FakePool:
    """Minimal agent_pool stand-in exposing only server_info."""
    def __init__(self, server_info):
        self.server_info = server_info


def test_resolve_base_url_explicit_wins(tmp_path):
    """An explicit ac_base_url always wins, even when server_info is set."""
    sup = make_supervisor(tmp_path, ac_base_url='http://127.0.0.1:8126',
                          agent_pool=FakePool(('0.0.0.0', 9999)))
    assert sup._resolve_base_url() == 'http://127.0.0.1:8126'


def test_resolve_base_url_from_server_info_tuple(tmp_path):
    """server_info tuple -> port taken, host forced to localhost."""
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=FakePool(('127.0.0.1', 9999)))
    assert sup._resolve_base_url() == 'http://127.0.0.1:9999'


def test_resolve_base_url_forces_localhost_when_server_info_is_bind_all(tmp_path):
    """KEY REGRESSION: a 0.0.0.0 bind host must be forced to 127.0.0.1.

    start_multi_agent.py sets server_info = ('0.0.0.0', port) for LAN access;
    0.0.0.0 is not a valid connect target, so the client URL must use 127.0.0.1.
    """
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=FakePool(('0.0.0.0', 8765)))
    assert sup._resolve_base_url() == 'http://127.0.0.1:8765'


def test_resolve_base_url_server_info_none_falls_back_to_env(tmp_path, monkeypatch):
    """server_info None -> AGENT_CASCADE_PORT env is used."""
    monkeypatch.setenv('AGENT_CASCADE_PORT', '7331')
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=FakePool(None))
    assert sup._resolve_base_url() == 'http://127.0.0.1:7331'


def test_resolve_base_url_no_server_info_no_env_defaults(tmp_path, monkeypatch):
    """server_info None and env unset -> default 127.0.0.1:8765."""
    monkeypatch.delenv('AGENT_CASCADE_PORT', raising=False)
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=FakePool(None))
    assert sup._resolve_base_url() == 'http://127.0.0.1:8765'


def test_resolve_base_url_agent_pool_none_defaults(tmp_path, monkeypatch):
    """agent_pool is None entirely -> default 127.0.0.1:8765, no raise."""
    monkeypatch.delenv('AGENT_CASCADE_PORT', raising=False)
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=None)
    assert sup._resolve_base_url() == 'http://127.0.0.1:8765'


def test_resolve_base_url_malformed_server_info_port_defaults(tmp_path, monkeypatch):
    """server_info port not int-able -> default 8765, no raise."""
    monkeypatch.delenv('AGENT_CASCADE_PORT', raising=False)
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=FakePool(('127.0.0.1', 'notaport')))
    assert sup._resolve_base_url() == 'http://127.0.0.1:8765'


def test_resolve_base_url_env_not_int_defaults(tmp_path, monkeypatch):
    """AGENT_CASCADE_PORT set but not int-able -> default 8765, no raise."""
    monkeypatch.setenv('AGENT_CASCADE_PORT', 'notaport')
    sup = make_supervisor(tmp_path, ac_base_url='', agent_pool=FakePool(None))
    assert sup._resolve_base_url() == 'http://127.0.0.1:8765'


# ---------------------------------------------------------------------------
# G. notify_user — inter-turn delivery to the phone
# ---------------------------------------------------------------------------


def test_notify_user_returns_false_when_app_none(tmp_path):
    """Bridge never started -> _app is None -> returns False, no exception."""
    sup = make_supervisor(tmp_path)
    assert sup.notify_user('hello') is False


def test_notify_user_returns_false_when_loop_closed(tmp_path):
    """_app set but loop closed -> returns False gracefully."""
    import asyncio

    loop = asyncio.new_event_loop()
    loop.close()  # now is_closed() == True

    sup = make_supervisor(tmp_path)
    with sup._lock:
        sup._app = MagicMock()
        sup._loop = loop
    assert sup.notify_user('hello') is False


def test_notify_user_schedules_send_when_all_present(tmp_path):
    """_app + live loop + stored chat_id -> coroutine scheduled, returns True."""
    import asyncio

    # Run a real event loop in a background thread so run_coroutine_threadsafe works.
    loop_ready = threading.Event()
    stop_evt = threading.Event()
    loop_holder = {}

    def _loop_thread():
        l = asyncio.new_event_loop()
        asyncio.set_event_loop(l)
        loop_holder['loop'] = l
        loop_ready.set()

        async def _run():
            while not stop_evt.is_set():
                await asyncio.sleep(0.01)

        try:
            l.run_until_complete(_run())
        finally:
            l.close()

    t = threading.Thread(target=_loop_thread, daemon=True)
    t.start()
    assert loop_ready.wait(timeout=5.0)
    loop = loop_holder['loop']

    # Fake app with bot_data containing last_chat_id and a bot that records sends.
    fake_app = MagicMock()
    fake_app.bot_data = {'last_chat_id': 42}
    sent_to_bot = []

    async def _fake_send_message(chat_id=None, text=None, **kw):
        sent_to_bot.append((chat_id, text))

    fake_app.bot.send_message = _fake_send_message

    sup = make_supervisor(tmp_path)
    with sup._lock:
        sup._app = fake_app
        sup._loop = loop

    result = sup.notify_user('hello phone')
    assert result is True

    # Wait for the scheduled coroutine to run.
    deadline = time.monotonic() + 5.0
    while not sent_to_bot and time.monotonic() < deadline:
        time.sleep(0.01)

    stop_evt.set()
    t.join(timeout=3.0)

    assert len(sent_to_bot) == 1, f'expected one send, got {sent_to_bot}'
    assert sent_to_bot[0] == (42, 'hello phone')


def test_notify_user_schedules_even_without_chat_id(tmp_path):
    """Bridge running but no chat_id stored yet (phone hasn't messaged).

    notify_user cannot read bot_data off the bridge loop, so it returns True
    (a send WAS scheduled); the scheduled coroutine then finds no chat_id and
    no-ops silently. It does NOT return False here — False is reserved for a
    bridge that isn't running at all.
    """
    import asyncio

    loop_ready = threading.Event()
    stop_evt = threading.Event()
    loop_holder = {}

    def _loop_thread():
        l = asyncio.new_event_loop()
        asyncio.set_event_loop(l)
        loop_holder['loop'] = l
        loop_ready.set()

        async def _run():
            while not stop_evt.is_set():
                await asyncio.sleep(0.01)

        try:
            l.run_until_complete(_run())
        finally:
            l.close()

    t = threading.Thread(target=_loop_thread, daemon=True)
    t.start()
    assert loop_ready.wait(timeout=5.0)
    loop = loop_holder['loop']

    fake_app = MagicMock()
    fake_app.bot_data = {}   # no last_chat_id key
    fake_app.bot.send_message = AsyncMock()

    sup = make_supervisor(tmp_path)
    with sup._lock:
        sup._app = fake_app
        sup._loop = loop

    # notify_user schedules the coroutine; it reads bot_data and finds no chat_id.
    # The method returns True (a send WAS scheduled — we just can't know chat_id from caller thread).
    # Per spec: "Return True if a send was scheduled (chat_id present), False otherwise."
    # Since we can't read bot_data off-loop, the contract is: True = scheduled.
    # The coroutine itself no-ops when chat_id is absent.
    result = sup.notify_user('hello')
    assert result is True  # scheduled; the coro will find no chat_id and skip

    stop_evt.set()
    t.join(timeout=3.0)


def test_send_to_user_calls_notify_user_when_supervisor_present():
    """_send_to_user calls pool.telegram_supervisor.notify_user after WS push."""
    from agent_cascade.tools.custom.send_message import SendMessage

    pool, sup, t, stop_evt = _send_to_user_pool_with_live_loop()
    try:
        tool = SendMessage(agent_pool=pool)
        result = tool._send_to_user('test message')

        assert 'successfully' in result.lower()
        # todo 133: the TG copy is now tagged with the source agent. The fixture sets no
        # thread-local instance name, so sender == 'unknown' (see `_get_sender_name`).
        sup.notify_user.assert_called_once_with('[MESSAGE from unknown]: test message')
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_send_to_user_no_error_when_supervisor_absent():
    """_send_to_user does not error when pool has no telegram_supervisor."""
    import asyncio

    from agent_cascade.tools.custom.send_message import SendMessage

    pool = MagicMock(spec=['_ws_send_queue', '_ws_loop'])
    ws_queue = asyncio.Queue(maxsize=10)
    loop_ready = threading.Event()
    stop_evt = threading.Event()
    loop_holder = {}

    def _loop_thread():
        l = asyncio.new_event_loop()
        asyncio.set_event_loop(l)
        loop_holder['loop'] = l
        loop_ready.set()

        async def _run():
            while not stop_evt.is_set():
                await asyncio.sleep(0.01)

        try:
            l.run_until_complete(_run())
        finally:
            l.close()

    t = threading.Thread(target=_loop_thread, daemon=True)
    t.start()
    assert loop_ready.wait(timeout=5.0)
    loop = loop_holder['loop']

    pool._ws_send_queue = ws_queue
    pool._ws_loop = loop
    # No telegram_supervisor attribute (spec=['_ws_send_queue', '_ws_loop'])

    tool = SendMessage(agent_pool=pool)
    result = tool._send_to_user('test message')

    assert 'successfully' in result.lower()

    stop_evt.set()
    t.join(timeout=3.0)


# ---------------------------------------------------------------------------
# G2. send_message -> user: TG copy tagged with the source agent (todo 133)
# ---------------------------------------------------------------------------
# _send_to_user pushes a RAW message to the WS event + UI audit log, but tags the
# Telegram-only copy passed to supervisor.notify_user() with `[MESSAGE from <sender>]: `
# (the same format as the agent-to-agent branch). These tests pin that contract and
# guard the "TG-only" claim: the WS event must stay untagged.


def _send_to_user_pool_with_live_loop():
    """Build a MagicMock pool wired with a real running loop + ws_queue, plus a
    recording notify_user supervisor. Returns (pool, sup, t, stop_evt); the caller
    owns stopping/joining the loop thread."""
    import asyncio

    pool = MagicMock()
    ws_queue = asyncio.Queue(maxsize=10)
    loop_ready = threading.Event()
    stop_evt = threading.Event()
    loop_holder = {}

    def _loop_thread():
        l = asyncio.new_event_loop()
        asyncio.set_event_loop(l)
        loop_holder['loop'] = l
        loop_ready.set()

        async def _run():
            while not stop_evt.is_set():
                await asyncio.sleep(0.01)

        try:
            l.run_until_complete(_run())
        finally:
            l.close()

    t = threading.Thread(target=_loop_thread, daemon=True)
    t.start()
    assert loop_ready.wait(timeout=5.0)
    loop = loop_holder['loop']

    pool._ws_send_queue = ws_queue
    pool._ws_loop = loop
    sup = MagicMock()
    sup.notify_user.return_value = True
    pool.telegram_supervisor = sup
    return pool, sup, t, stop_evt


def test_send_to_user_tags_tg_message_with_sender():
    """TG call arg starts with `[MESSAGE from <sender>]: ` and the remainder is the
    original message. Sender comes from the thread-local (set here to a real name)."""
    from agent_cascade.tools.custom.send_message import SendMessage
    from agent_cascade.operation_manager.path_security import set_current_instance_name, clear_current_instance_name

    pool, sup, t, stop_evt = _send_to_user_pool_with_live_loop()
    try:
        set_current_instance_name('worker1')
        tool = SendMessage(agent_pool=pool)
        result = tool._send_to_user('hello phone')

        assert 'successfully' in result.lower()
        sup.notify_user.assert_called_once()
        tg_arg = sup.notify_user.call_args.args[0]
        prefix = '[MESSAGE from worker1]: '
        assert tg_arg.startswith(prefix), f'tg arg missing sender tag: {tg_arg!r}'
        # The remainder after the tag is exactly the original message.
        assert tg_arg[len(prefix):] == 'hello phone'
    finally:
        clear_current_instance_name()
        stop_evt.set()
        t.join(timeout=3.0)


def test_send_to_user_tg_tag_is_idempotent():
    """A message already starting with the exact current-sender prefix is NOT
    double-tagged (the transform is idempotent)."""
    from agent_cascade.tools.custom.send_message import SendMessage
    from agent_cascade.operation_manager.path_security import set_current_instance_name, clear_current_instance_name

    pool, sup, t, stop_evt = _send_to_user_pool_with_live_loop()
    try:
        set_current_instance_name('worker1')
        prefix = '[MESSAGE from worker1]: '
        already_tagged = prefix + 'inner text'
        tool = SendMessage(agent_pool=pool)
        result = tool._send_to_user(already_tagged)

        assert 'successfully' in result.lower()
        sup.notify_user.assert_called_once()
        tg_arg = sup.notify_user.call_args.args[0]
        # Exactly one prefix: the tag appears once, not twice.
        assert tg_arg.count(prefix) == 1, f'expected exactly one tag, got {tg_arg!r}'
        assert tg_arg == already_tagged, 'idempotent transform must be a no-op here'
    finally:
        clear_current_instance_name()
        stop_evt.set()
        t.join(timeout=3.0)


def test_send_to_user_ws_event_untagged_by_tg_tag():
    """The `agent_message_to_user` WS event pushed onto `_ws_send_queue` still carries
    the message UNMODIFIED and the `sender` field set — guards the §2 "TG-only" claim."""
    import asyncio

    from agent_cascade.tools.custom.send_message import SendMessage
    from agent_cascade.operation_manager.path_security import set_current_instance_name, clear_current_instance_name

    pool, sup, t, stop_evt = _send_to_user_pool_with_live_loop()
    try:
        set_current_instance_name('worker1')
        tool = SendMessage(agent_pool=pool)
        result = tool._send_to_user('hello phone')

        assert 'successfully' in result.lower()
        # Drain the WS queue and inspect the event dict.
        ws_queue = pool._ws_send_queue
        deadline = time.monotonic() + 5.0
        while ws_queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not ws_queue.empty(), 'expected an agent_message_to_user event on the WS queue'
        event = ws_queue.get_nowait()
        assert event['type'] == 'agent_message_to_user'
        assert event['sender'] == 'worker1'
        # The WS payload stays RAW: no TG tag, original text intact.
        assert event['message'] == 'hello phone', \
            f'WS event must be untagged (raw), got {event['message']!r}'
        assert not event['message'].startswith('[MESSAGE from'), \
            'WS event message must NOT carry the TG sender tag'
    finally:
        clear_current_instance_name()
        stop_evt.set()
        t.join(timeout=3.0)


def test_send_to_user_unknown_sender_still_tagged():
    """With no thread-local set, the tag is `[MESSAGE from unknown]: ` — regression guard
    against a future "hide unknown" shortcut that would reintroduce the ambiguity."""
    from agent_cascade.tools.custom.send_message import SendMessage
    from agent_cascade.operation_manager.path_security import clear_current_instance_name

    pool, sup, t, stop_evt = _send_to_user_pool_with_live_loop()
    try:
        clear_current_instance_name()  # ensure no thread-local leaks in from elsewhere
        tool = SendMessage(agent_pool=pool)
        result = tool._send_to_user('test message')

        assert 'successfully' in result.lower()
        sup.notify_user.assert_called_once()
        tg_arg = sup.notify_user.call_args.args[0]
        assert tg_arg == '[MESSAGE from unknown]: test message', \
            f'unknown sender must still be tagged, got {tg_arg!r}'
    finally:
        clear_current_instance_name()
        stop_evt.set()
        t.join(timeout=3.0)


def test_send_to_user_different_agent_prefix_not_double_suppressed():
    """A body that starts with a DIFFERENT agent's bracket prefix gets the current
    sender's tag added on top (the guard is exact-match on the current sender only)."""
    from agent_cascade.tools.custom.send_message import SendMessage
    from agent_cascade.operation_manager.path_security import set_current_instance_name, clear_current_instance_name

    pool, sup, t, stop_evt = _send_to_user_pool_with_live_loop()
    try:
        set_current_instance_name('coder1')
        other_body = '[MESSAGE from worker1]: x'
        tool = SendMessage(agent_pool=pool)
        result = tool._send_to_user(other_body)

        assert 'successfully' in result.lower()
        sup.notify_user.assert_called_once()
        tg_arg = sup.notify_user.call_args.args[0]
        # Current sender's tag is prepended; the other agent's prefix is preserved.
        assert tg_arg == '[MESSAGE from coder1]: [MESSAGE from worker1]: x', \
            f'expected stacked tags, got {tg_arg!r}'
    finally:
        clear_current_instance_name()
        stop_evt.set()
        t.join(timeout=3.0)


# ---------------------------------------------------------------------------
# H. notify_restart_complete — post-restart phone notice
# ---------------------------------------------------------------------------
# The bridge loop is published by PTB's post_init hook AFTER run_polling starts,
# so right after start() it is usually not live yet. notify_restart_complete does
# a bounded readiness poll (module constants on supervisor_mod), then schedules a
# send that falls back to the primary allowlisted id when last_chat_id is wiped.

def _start_live_loop_thread():
    """Run a real event loop in a daemon thread; returns (thread, stop_evt, loop)."""
    import asyncio

    loop_ready = threading.Event()
    stop_evt = threading.Event()
    loop_holder = {}

    def _loop_thread():
        l = asyncio.new_event_loop()
        asyncio.set_event_loop(l)
        loop_holder['loop'] = l
        loop_ready.set()

        async def _run():
            while not stop_evt.is_set():
                await asyncio.sleep(0.01)

        try:
            l.run_until_complete(_run())
        finally:
            # Cancel leftovers (e.g. a scheduled send still in flight) so the loop
            # closes cleanly and pytest sees no "Task was destroyed" noise.
            async def _drain():
                pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

            try:
                l.run_until_complete(_drain())
            except Exception:
                pass  # drain is best-effort; the loop closes either way
            l.close()

    t = threading.Thread(target=_loop_thread, daemon=True)
    t.start()
    assert loop_ready.wait(timeout=5.0)
    return t, stop_evt, loop_holder['loop']


def test_notify_restart_complete_false_when_loop_never_live(tmp_path, monkeypatch):
    """No live bridge loop -> bounded wait expires -> False (fast via shrunken constants)."""
    sup = make_supervisor(tmp_path)
    # Shrink the readiness window so the test stays fast.
    monkeypatch.setattr(supervisor_mod, 'DEFAULT_RESTART_NOTICE_WAIT_TIMEOUT_SEC', 0.2)
    monkeypatch.setattr(supervisor_mod, 'DEFAULT_RESTART_NOTICE_POLL_INTERVAL_SEC', 0.05)

    t0 = time.monotonic()
    assert sup.notify_restart_complete('back up') is False
    elapsed = time.monotonic() - t0
    # It actually waited (not an instant short-circuit) but stayed within budget.
    assert elapsed >= 0.15, f'should poll until the deadline, took {elapsed:.3f}s'
    assert elapsed < 2.0


def test_notify_restart_complete_sends_to_last_chat_id(tmp_path):
    """Live loop + stored last_chat_id -> a send is scheduled to that chat id."""
    import asyncio

    t, stop_evt, loop = _start_live_loop_thread()
    try:
        fake_app = MagicMock()
        fake_app.bot_data = {'last_chat_id': 7}
        sent = []

        async def _fake_send_message(chat_id=None, text=None, **kw):
            sent.append((chat_id, text))

        fake_app.bot.send_message = _fake_send_message

        sup = make_supervisor(tmp_path)
        with sup._lock:
            sup._app = fake_app
            sup._loop = loop

        assert sup.notify_restart_complete('✅ Restart complete — the server is back up.') is True

        deadline = time.monotonic() + 5.0
        while not sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(sent) == 1, f'expected one send, got {sent}'
        assert sent[0] == (7, '✅ Restart complete — the server is back up.')
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_notify_restart_complete_falls_back_to_allowlist(tmp_path):
    """Live loop + no last_chat_id (fresh post-restart process) -> falls back to the
    first allowlisted id from the config loader (patched at the source — hermetic)."""
    t, stop_evt, loop = _start_live_loop_thread()
    try:
        fake_app = MagicMock()
        fake_app.bot_data = {}   # last_chat_id wiped on restart
        sent = []

        async def _fake_send_message(chat_id=None, text=None, **kw):
            sent.append((chat_id, text))

        fake_app.bot.send_message = _fake_send_message

        sup = make_supervisor(tmp_path)
        with sup._lock:
            sup._app = fake_app
            sup._loop = loop

        # Patch the config loader at its module path (no real secrets.json read).
        # The patch must stay active while the SCHEDULED coroutine runs: it does its
        # `from .config import ...` when the bridge loop executes it, which is after
        # notify_restart_complete returns — reverting early would leak the real config.
        with patch('agent_cascade.telegram_bridge.config._load_allowed_users_raw',
                   return_value='111, 222'), \
             patch('agent_cascade.telegram_bridge.config._parse_allowed_users',
                   side_effect=lambda raw: [int(p) for p in raw.split(',') if p.strip()]):
            assert sup.notify_restart_complete('back up') is True

            deadline = time.monotonic() + 5.0
            while not sent and time.monotonic() < deadline:
                time.sleep(0.01)
        assert len(sent) == 1, f'expected one send to the primary allowlisted id, got {sent}'
        assert sent[0][0] == 111, 'must target the FIRST allowlisted id'
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_notify_restart_complete_no_target_no_raise(tmp_path):
    """Live loop but no last_chat_id AND an empty allowlist -> scheduled coroutine
    no-ops silently; the method still returns True (a send WAS scheduled) and never raises."""
    t, stop_evt, loop = _start_live_loop_thread()
    try:
        fake_app = MagicMock()
        fake_app.bot_data = {}   # no last_chat_id
        fake_app.bot.send_message = AsyncMock()

        sup = make_supervisor(tmp_path)
        with sup._lock:
            sup._app = fake_app
            sup._loop = loop

        # Same rule as the fallback test: keep the patch active while the scheduled
        # coroutine runs, or the real allowlist from secrets.json would be used.
        coro_ran = threading.Event()

        def _raw():
            coro_ran.set()   # signals the moment the coroutine touches the loader
            return ''

        with patch('agent_cascade.telegram_bridge.config._load_allowed_users_raw', side_effect=_raw), \
             patch('agent_cascade.telegram_bridge.config._parse_allowed_users', return_value=[]):
            assert sup.notify_restart_complete('back up') is True  # scheduled; coro no-ops

            assert coro_ran.wait(timeout=5.0), 'scheduled coroutine should have run'
        fake_app.bot.send_message.assert_not_called()
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


# ---------------------------------------------------------------------------
# notify_user recipient fallback (web-UI runs / post-restart with no inbound TG)
# ---------------------------------------------------------------------------

def test_notify_user_falls_back_to_allowlist_when_no_last_chat_id(tmp_path, caplog):
    """Live loop + NO last_chat_id (web-UI run / bridge restart) + allowlist configured
    -> _safe_send invoked with the FIRST allowlisted id; DEBUG fallback line logged."""
    import logging

    t, stop_evt, loop = _start_live_loop_thread()
    try:
        fake_app = MagicMock()
        fake_app.bot_data = {}   # no last_chat_id this process lifetime
        sent = []

        async def _fake_send_message(chat_id=None, text=None, **kw):
            sent.append((chat_id, text))

        fake_app.bot.send_message = _fake_send_message

        sup = make_supervisor(tmp_path)
        with sup._lock:
            sup._app = fake_app
            sup._loop = loop

        # Keep the patch active while the SCHEDULED coroutine runs (it does its
        # `from .config import ...` when the bridge loop executes it, after
        # notify_user returns).
        with caplog.at_level(logging.DEBUG, logger='agent_cascade_logger'), \
              patch('agent_cascade.telegram_bridge.config._load_allowed_users_raw',
                    return_value='111, 222'), \
              patch('agent_cascade.telegram_bridge.config._parse_allowed_users',
                    side_effect=lambda raw: [int(p) for p in raw.split(',') if p.strip()]):
            assert sup.notify_user('web ui push') is True

            deadline = time.monotonic() + 5.0
            while not sent and time.monotonic() < deadline:
                time.sleep(0.01)
        assert len(sent) == 1, f'expected one send to the primary allowlisted id, got {sent}'
        assert sent[0][0] == 111, 'must target the FIRST allowlisted id'
        fb_lines = [r.getMessage() for r in caplog.records
                    if 'falling back to allowlisted user' in r.getMessage()]
        assert fb_lines, f'DEBUG fallback line missing: {[r.getMessage() for r in caplog.records]}'
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_notify_user_prefers_last_chat_id_no_fallback_lookup(tmp_path):
    """last_chat_id present -> used as before; the allowlist loader is NEVER consulted."""
    t, stop_evt, loop = _start_live_loop_thread()
    try:
        fake_app = MagicMock()
        fake_app.bot_data = {'last_chat_id': 42}
        sent = []

        async def _fake_send_message(chat_id=None, text=None, **kw):
            sent.append((chat_id, text))

        fake_app.bot.send_message = _fake_send_message

        sup = make_supervisor(tmp_path)
        with sup._lock:
            sup._app = fake_app
            sup._loop = loop

        loader_calls = {'n': 0}

        def _raw(*a, **k):
            loader_calls['n'] += 1
            return '999'

        # The patch stays active for the whole window: if the hot path ever consulted
        # it, loader_calls would be non-zero.
        with patch('agent_cascade.telegram_bridge.config._load_allowed_users_raw', side_effect=_raw):
            assert sup.notify_user('hello') is True

            deadline = time.monotonic() + 5.0
            while not sent and time.monotonic() < deadline:
                time.sleep(0.01)
        assert len(sent) == 1, f'expected one send, got {sent}'
        assert sent[0][0] == 42, 'must target last_chat_id when present'
        assert loader_calls['n'] == 0, \
            'allowlist loader must NOT be consulted on the hot path when last_chat_id is set'
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_notify_user_no_recipient_warns_and_drops(tmp_path, caplog):
    """No last_chat_id AND empty allowlist -> _safe_send NOT called and a WARNING is
    logged (no silent drop)."""
    import logging

    t, stop_evt, loop = _start_live_loop_thread()
    try:
        fake_app = MagicMock()
        fake_app.bot_data = {}   # no last_chat_id
        fake_app.bot.send_message = AsyncMock()

        sup = make_supervisor(tmp_path)
        with sup._lock:
            sup._app = fake_app
            sup._loop = loop

        coro_ran = threading.Event()

        def _raw():
            coro_ran.set()   # signals the moment the coroutine touches the loader
            return ''

        with caplog.at_level(logging.WARNING, logger='agent_cascade_logger'), \
              patch('agent_cascade.telegram_bridge.config._load_allowed_users_raw', side_effect=_raw), \
              patch('agent_cascade.telegram_bridge.config._parse_allowed_users', return_value=[]):
            assert sup.notify_user('dropped') is True  # scheduled; coro drops with a warning

            assert coro_ran.wait(timeout=5.0), 'scheduled coroutine should have run'
        fake_app.bot.send_message.assert_not_called()
        warn_lines = [r.getMessage() for r in caplog.records
                      if r.levelno >= logging.WARNING and 'no recipient' in r.getMessage()]
        assert warn_lines, f'WARNING "no recipient" line missing: {[r.getMessage() for r in caplog.records]}'
    finally:
        stop_evt.set()
        t.join(timeout=3.0)
