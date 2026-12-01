"""Contract tests for ``ACClient.trigger_job`` (BUG_0377 Commit 4).

The command layer tests stub the client with a fake, so the REAL client's HTTP
contract is otherwise untested. This pins the three behaviors that matter and that
``_token_post`` would get wrong: 202 is success (not an error), non-2xx raises
``ACError`` carrying ``status_code``, and a 401 re-handshakes exactly once then
fails. No httpx and no network — ``_request``/``ensure_token``/``invalidate_token``
are replaced on a bare instance (built with ``__new__`` so ``__init__`` does not open
a client), and the fakes are explicit (not MagicMock) to avoid auto-attribute traps.

Run serially (pytest.ini pins xdist in addopts):
    python -m pytest tests/test_ac_client_trigger_job.py -v -o addopts="" --timeout=60
"""

import asyncio
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.absolute()
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.telegram_bridge.ac_client import ACClient, ACError  # noqa: E402


def _run(coro):
    """Run an async coroutine to completion on a fresh event loop."""
    return asyncio.new_event_loop().run_until_complete(coro)


class _Resp:
    """Minimal httpx-like response: status_code, .json(), .text."""

    def __init__(self, status_code, body=None, text='error body'):
        self.status_code = status_code
        self._body = {} if body is None else body
        self.text = text

    def json(self):
        return self._body


def _client(responses):
    """A bare ACClient whose transport is replaced by queued fake responses.

    Returns (client, calls) where ``calls`` records each _request's args so tests can
    assert the endpoint, verb, and body the client actually sends.
    """
    obj = ACClient.__new__(ACClient)   # skip __init__ (no httpx session, no handshake)

    async def ensure_token():
        return ('tok',)

    obj.ensure_token = ensure_token
    obj.invalidate_token = lambda: None

    calls = []
    seq = list(responses)

    async def _request(method, path, params=None, json=None, **kw):
        calls.append({'method': method, 'path': path, 'json': json})
        return seq.pop(0)

    obj._request = _request
    return obj, calls


def test_trigger_job_202_is_success_and_forwards_payload():
    """202 Accepted returns the JSON body (the run is queued, not inline) and posts the right body."""
    obj, calls = _client([_Resp(202, {'status': 'queued', 'job_id': 'quick'})])
    result = _run(obj.trigger_job('quick', {'text': 'hi'}))
    assert result == {'status': 'queued', 'job_id': 'quick'}
    assert calls[0]['method'] == 'POST'
    assert calls[0]['path'] == '/api/jobs/trigger'
    assert calls[0]['json'] == {'job_id': 'quick', 'payload': {'text': 'hi'}}


def test_trigger_job_omits_effort_when_unset():
    """No effort argument -> body is exactly job_id+payload (server keeps job default)."""
    obj, calls = _client([_Resp(202, {'status': 'queued', 'job_id': 'quick'})])
    _run(obj.trigger_job('quick', {'text': 'hi'}))
    assert 'effort' not in calls[0]['json']


def test_trigger_job_forwards_effort_when_set():
    """A given effort is forwarded as a top-level body field."""
    obj, calls = _client([_Resp(202, {'status': 'queued', 'job_id': 'quick'})])
    _run(obj.trigger_job('quick', {'text': 'hi'}, effort='high'))
    assert calls[0]['json'] == {'job_id': 'quick', 'payload': {'text': 'hi'}, 'effort': 'high'}


@pytest.mark.parametrize('status_code', [404, 503, 501, 500])
def test_trigger_job_maps_error_status_to_acerror(status_code):
    """Each non-2xx raises ACError carrying the HTTP status; the code is exposed for mapping."""
    obj, _ = _client([_Resp(status_code, text='server says no')])
    with pytest.raises(ACError) as ei:
        _run(obj.trigger_job('quick', {'text': 'hi'}))
    assert ei.value.status_code == status_code
    assert str(status_code) in str(ei.value)


def test_trigger_job_401_rehandshakes_then_succeeds():
    """First 401 invalidates the token and retries exactly once; the retry's 202 is returned."""
    obj, calls = _client([_Resp(401), _Resp(202, {'status': 'queued'})])
    result = _run(obj.trigger_job('quick', {'text': 'hi'}))
    assert result == {'status': 'queued'}
    assert len(calls) == 2            # one retry after re-handshake


def test_trigger_job_401_twice_raises_with_status():
    """A second 401 (after the single retry) does not loop forever; it raises ACError(401)."""
    obj, calls = _client([_Resp(401, text='still unauthorized'), _Resp(401, text='still unauthorized')])
    with pytest.raises(ACError) as ei:
        _run(obj.trigger_job('quick', {'text': 'hi'}))
    assert ei.value.status_code == 401
    assert len(calls) == 2            # retried once, then gave up (no infinite loop)


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v', '-o', 'addopts=', '--timeout=60']))
