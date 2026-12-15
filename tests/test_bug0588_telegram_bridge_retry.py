"""Regression tests for BUG_0588 — Telegram bridge retry storm (closed event loop).

The bridge's per-attempt PTB Application reuses ``asyncio.get_event_loop()``,
which on Py3.12 returns the PREVIOUS attempt's already-closed loop WITHOUT
raising. PTB closes the loop in its ``finally`` without ``set_event_loop(None)``,
so the next attempt's ``run_until_complete`` dies instantly with
``RuntimeError: Event loop is closed`` and the whole ``max_restart_attempts``
budget is burned in the same millisecond — a single transient network blip
permanently kills the bridge for the process lifetime.

The fix (``supervisor.py``) resets the thread's loop policy
(``asyncio.set_event_loop(None)``) before each attempt and in the per-attempt
``finally``, so PTB's fresh-loop branch is taken on every retry; and it
classifies the failure so a closed-loop defect is not retried as if it were a
transient network blip.
"""
import asyncio
import threading

from agent_cascade.telegram_bridge import supervisor as sup
from agent_cascade.telegram_bridge.supervisor import (
    TelegramBridgeSupervisor,
    _classify_bridge_error,
)


def _transient_exc():
    """A transient network error, using the real PTB class when available."""
    try:
        from telegram.error import TimedOut
        return TimedOut('connect timed out')
    except Exception:  # hermetic fallback: name-matched class
        class _TimedOut(Exception):
            pass
        return _TimedOut('connect timed out')


# ── Mechanism: the load-bearing claim ─────────────────────────────────────

def test_set_event_loop_none_forces_ptb_fresh_loop_branch():
    """Prove the fix's mechanism in a non-main thread (the tg-bridge thread).

    - A closed loop is returned by ``get_event_loop()`` WITHOUT raising (the bug
      precondition: PTB's fresh-loop branch is never taken).
    - ``set_event_loop(None)`` makes ``get_event_loop()`` raise -> PTB's
      except-branch creates a fresh loop.
    """
    result = {}

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.close()  # PTB closes the loop in its finally, no set_event_loop(None)
        returned = asyncio.get_event_loop()  # returns the CLOSED loop (no raise)
        result['closed_returned'] = returned.is_closed()
        # The fix:
        asyncio.set_event_loop(None)
        try:
            asyncio.get_event_loop()
            result['raises_after_reset'] = False
        except RuntimeError:
            result['raises_after_reset'] = True

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert result['closed_returned'] is True
    assert result['raises_after_reset'] is True


# ── Classifier ────────────────────────────────────────────────────────────

def test_classify_closed_loop_is_non_retryable():
    assert _classify_bridge_error(RuntimeError('Event loop is closed')) == 'closed-loop'
    # A non-loop RuntimeError is NOT the closed-loop defect.
    assert _classify_bridge_error(RuntimeError('some other runtime problem')) == 'other'


def test_classify_transient_network_errors():
    assert _classify_bridge_error(_transient_exc()) == 'transient'
    try:
        import httpx
        assert _classify_bridge_error(httpx.ConnectTimeout('x')) == 'transient'
    except Exception:  # httpx not installed in this env
        pass
    # Hermetic name-based fallback: a plain exception named ConnectTimeout.
    class ConnectTimeout(Exception):
        pass
    assert _classify_bridge_error(ConnectTimeout('x')) == 'transient'


def test_classify_other():
    assert _classify_bridge_error(ValueError('boom')) == 'other'


def test_classify_bad_request_not_transient():
    """PTB's BadRequest is a *subclass* of NetworkError but a deterministic
    payload rejection (bad API request), not a transient network blip — it must
    NOT be classified 'transient'."""
    try:
        from telegram.error import BadRequest
        assert _classify_bridge_error(BadRequest('bad payload')) == 'other'
    except Exception:  # PTB not installed: name-matched fake falls to 'other'
        class BadRequest(Exception):
            pass
        assert _classify_bridge_error(BadRequest('bad payload')) == 'other'


# ── End-to-end: the retry storm is fixed ─────────────────────────────────

class _FakeApp:
    """Mimics PTB ``Application.run_polling``'s loop acquisition + close."""

    def __init__(self):
        self.attempts = 0
        self.loops_created = 0
        self.saw_closed_loop = False

    def run_polling(self, **kw):
        # PTB _application.py::__run loop acquisition (the BUG_0588 shape):
        try:
            loop = asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loops_created += 1
        self.attempts += 1
        if loop.is_closed():
            # Real PTB: run_until_complete on a closed loop dies here.
            self.saw_closed_loop = True
            raise RuntimeError('Event loop is closed')
        if self.attempts == 1:
            # Transient network failure; PTB closes the loop in its finally
            # WITHOUT set_event_loop(None), leaving the closed loop as the
            # thread's current loop.
            loop.close()
            raise _transient_exc()
        # Attempt 2+: clean return -> no restart.
        return None


def _make_supervisor(monkeypatch, app):
    """Wire the supervisor to a fake app + neutral config, zero backoff."""
    monkeypatch.setattr(sup, '_build_app', lambda cfg, ac: app)
    monkeypatch.setattr(
        'agent_cascade.telegram_bridge.config.load_config', lambda: object())
    monkeypatch.setattr(
        'agent_cascade.telegram_bridge.config.validate_config', lambda cfg: [])
    monkeypatch.setattr(
        'agent_cascade.telegram_bridge.ac_client.ACClient',
        lambda base_url, target_agent: object())
    return TelegramBridgeSupervisor(
        ac_base_url='http://127.0.0.1:1',
        backoff_base=0.0, backoff_cap=0.0, max_restart_attempts=5)


def test_retry_uses_fresh_loop_not_closed(monkeypatch):
    """Attempt 1 fails transiently (and closes the loop); attempts 2+ must use a
    FRESH loop and genuinely retry — NOT die instantly with 'Event loop is
    closed' (the BUG_0588 storm). A fresh loop also means PTB's shutdown() runs
    on a live loop, so the 'coroutine never awaited' warnings disappear."""
    app = _FakeApp()
    supv = _make_supervisor(monkeypatch, app)
    supv._enabled = True

    t = threading.Thread(target=supv._run_loop)
    t.start()
    t.join(timeout=30)
    assert not t.is_alive(), 'bridge thread did not finish (deadlock?)'

    # The storm is fixed: NO attempt hit the closed-loop path.
    assert app.saw_closed_loop is False
    # Attempt 1 (transient) + attempt 2 (clean return) ran; fresh loops created.
    assert app.attempts == 2
    assert app.loops_created >= 2
    # No give-up.
    assert supv._error == ''
