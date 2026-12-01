"""Tests for the Telegram ``/quick`` command (BUG_0377 Commit 4).

Scope is the command layer only — no real HTTP and no AC server. ``ACClient.trigger_job``
is replaced by a hand-rolled fake (a deliberate ``SimpleNamespace``/class double, not a
``MagicMock``, so auto-created truthy attributes cannot mask a bug). Each error-path test
asserts a DISTINCT friendly message, so the mapping is discriminating: a handler that
ignored the HTTP status would fail at least one of them.

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_telegram_quick_command.py -v -o addopts="" --timeout=60
"""

import asyncio
import sys
from pathlib import Path

import pytest

# Ensure top-level imports work (mirror tests/test_telegram_bridge.py convention).
PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.telegram_bridge.ac_client import ACError  # noqa: E402
from agent_cascade.telegram_bridge.commands import (  # noqa: E402
    COMMANDS,
    CommandContext,
    _QUICK_USAGE,
    _cmd_quick,
    dispatch_command,
    parse_command,
)


def _run(coro):
    """Run an async coroutine to completion on a fresh event loop."""
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeAC:
    """Minimal stand-in for ACClient recording trigger_job calls.

    ``trigger_job`` records ``(job_id, payload)`` then runs ``impl`` (a sync callable
    that may raise). An explicit class rather than MagicMock so there are no auto-created
    attributes for the handler to read.
    """

    def __init__(self, impl=None):
        self.calls = []
        self.efforts = []
        self._impl = impl

    async def trigger_job(self, job_id, payload, effort=None):
        self.calls.append((job_id, payload))
        self.efforts.append(effort)
        if self._impl is not None:
            return self._impl(job_id, payload)
        return {'status': 'queued', 'job_id': job_id}


def _raise(status_code=None, message='boom'):
    """Return an impl that raises an ACError, optionally carrying a status code."""
    def _impl(_job_id, _payload):
        raise ACError(message, status_code=status_code)
    return _impl


# ---------------------------------------------------------------------------
# Parsing / registration
# ---------------------------------------------------------------------------

def test_parse_command_extracts_quick_payload():
    assert parse_command('/quick hello world') == ('quick', 'hello world')


def test_quick_command_is_registered():
    assert 'quick' in COMMANDS
    assert COMMANDS['quick'].run is _cmd_quick


# ---------------------------------------------------------------------------
# Happy path + payload shape
# ---------------------------------------------------------------------------

def test_quick_queues_with_text_payload():
    """A populated /quick calls trigger_job('quick', {'text': ...}) and confirms queued."""
    ac = FakeAC()
    ctx = CommandContext(ac=ac, cfg=None, args='summarise the changelog')
    reply = _run(_cmd_quick(ctx))
    assert reply == '✅ Quick job queued'
    assert ac.calls == [('quick', {'text': 'summarise the changelog'})]


def test_quick_strips_surrounding_whitespace():
    ac = FakeAC()
    _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='  hi there  ')))
    assert ac.calls == [('quick', {'text': 'hi there'})]


def test_quick_without_text_returns_usage_and_does_not_trigger():
    """An empty /quick must not queue an empty job."""
    ac = FakeAC()
    reply = _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='   ')))
    assert reply == _QUICK_USAGE
    assert ac.calls == []


def test_quick_with_effort_override_parses_notch_and_text():
    """A leading notch token overrides the job's effort and is not sent as text."""
    ac = FakeAC()
    _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='high write a haiku')))
    assert ac.calls == [('quick', {'text': 'write a haiku'})]
    assert ac.efforts == ['high']


def test_quick_without_leading_notch_sends_no_override():
    """A bare /quick <text> carries no override (effort=None -> job default applies)."""
    ac = FakeAC()
    _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='summarise the changelog')))
    assert ac.calls == [('quick', {'text': 'summarise the changelog'})]
    assert ac.efforts == [None]


def test_quick_single_word_is_text_not_effort():
    """A one-word message that happens to be a notch name is treated as text."""
    ac = FakeAC()
    _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='low')))
    assert ac.calls == [('quick', {'text': 'low'})]
    assert ac.efforts == [None]


# ---------------------------------------------------------------------------
# Error-path mapping (discriminating: distinct message per status)
# ---------------------------------------------------------------------------

def test_quick_unknown_job_surfaces_not_found():
    ac = FakeAC(_raise(status_code=404, message="job 'quick' not found or disabled"))
    reply = _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='hi')))
    assert reply == "⚠️ Job 'quick' not found"


def test_quick_stack_full_surfaces_back_off():
    ac = FakeAC(_raise(status_code=503, message='job stack full (depth 8)'))
    reply = _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='hi')))
    assert reply == '⚠️ Job stack is full, try again later'


def test_quick_swap_disabled_surfaces_setting_hint():
    ac = FakeAC(_raise(status_code=501, message='event jobs disabled'))
    reply = _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='hi')))
    assert reply == '⚠️ Stack swap is disabled in settings'


def test_quick_statusless_error_falls_back_to_generic():
    """A connection-drop style ACError (no status_code) still reports a readable failure."""
    ac = FakeAC(_raise(status_code=None, message='connection reset'))
    reply = _run(_cmd_quick(CommandContext(ac=ac, cfg=None, args='hi')))
    assert reply == '⚠️ /quick failed: connection reset'


# ---------------------------------------------------------------------------
# dispatch_command wiring (registry + fall-through not broken)
# ---------------------------------------------------------------------------

def test_dispatch_routes_quick_to_handler():
    ac = FakeAC()
    reply = _run(dispatch_command('/quick what is 2+2', ac, None))
    assert reply == '✅ Quick job queued'
    assert ac.calls == [('quick', {'text': 'what is 2+2'})]


def test_dispatch_quick_empty_args_returns_usage():
    ac = FakeAC()
    assert _run(dispatch_command('/quick', ac, None)) == _QUICK_USAGE
    assert ac.calls == []


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v', '-o', 'addopts=', '--timeout=60']))
