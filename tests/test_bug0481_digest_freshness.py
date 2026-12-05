"""BUG_0481 P1 — digest freshness guard.

A model reload wipes the engine's in-memory session catalog, so a cached
``session_digest`` captured under the previous process can only 409. The save
path now compares the digest's capture time to the autoloader's reported model
load time (``/v1/status`` ``uptime_s``) and SKIPS the doomed save instead of
spending a multi-GB round-trip on it. A probe hiccup (or a model the probe can't
account for) degrades OPEN — it sends the save exactly as before.

Hermetic: ``state_ops.probe_resident_models`` and ``httpx.post`` are patched; no
network. Run serially (xdist state-inheritance):
    python -m pytest tests/test_bug0481_digest_freshness.py -n 0 -q
"""

import threading
import time
from unittest.mock import MagicMock, patch

import agent_cascade.state_ops as state_ops
from agent_cascade.engine.helpers import _make_session_digest_callback

CAPABLE_EP = {
    'state_save_enabled': True,
    'api_base': 'http://127.0.0.1:1234/v1',
    'model': 'test-model',
}


class _Resp:
    def __init__(self, status_code=200, text=''):
        self.status_code = status_code
        self.text = text


def _make_instance(digest='deadbeef', captured_at=None, endpoint=CAPABLE_EP):
    """Stand-in AgentInstance carrying exactly the attributes the save seam reads."""
    inst = MagicMock()
    inst.instance_name = 'Maine'
    inst.kv_birth_ts = '20260101_000000'
    inst.agent_class = 'Orchestrator'
    inst._state_lock = threading.RLock()
    inst._state_label = None
    inst._last_endpoint_config = dict(endpoint)
    inst._session_digest = digest
    inst._session_digest_endpoint = (endpoint['api_base'], endpoint['model'])
    inst._session_digest_captured_at = captured_at
    return inst


def _residents(uptime_s, model='test-model'):
    return [{'id': model, 'uptime_s': uptime_s}]


def _run_save(inst, residents):
    """Run ``save_instance_state_result`` with a patched probe + POST.

    Returns ``(result, post)`` so a test can assert both the classified outcome and
    whether a doomed POST was actually spent.
    """
    with patch.object(state_ops, 'probe_resident_models', return_value=residents), \
         patch.object(state_ops.httpx, 'post', return_value=_Resp(200)) as post, \
         patch.object(state_ops, '_cleanup_old_states'):
        result = state_ops.save_instance_state_result(inst)
    return result, post


# ── Callback records a capture timestamp ─────────────────────────────────────


def test_callback_records_capture_timestamp():
    inst = _make_instance()
    inst._session_digest_captured_at = None
    cb = _make_session_digest_callback(inst)
    cb('abc123', 2)
    assert inst._session_digest == 'abc123'
    assert isinstance(inst._session_digest_captured_at, float), \
        'a captured digest must carry a wall-clock capture time for the freshness guard'


def test_callback_empty_digest_leaves_timestamp_untouched():
    inst = _make_instance()
    inst._session_digest_captured_at = None
    cb = _make_session_digest_callback(inst)
    cb('', 0)
    cb(None, None)
    assert inst._session_digest_captured_at is None, \
        'an empty digest must not mint a capture timestamp'


# ── Freshness guard: a digest that predates the current load is skipped ──────


def test_stale_digest_skips_save():
    """Digest captured 100 s ago, model reloaded 5 s ago → digest predates the load."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    result, post = _run_save(inst, _residents(uptime_s=5.0))
    assert result.saved is False
    assert result.status == 'skipped'
    assert 'stale' in result.reason.lower()
    assert post.called is False, 'a stale digest must not spend a doomed POST'


def test_fresh_digest_still_saves():
    """Digest captured 100 s ago, model has been up 200 s (loaded *before* the capture)
    → the digest is current for this load."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    result, post = _run_save(inst, _residents(uptime_s=200.0))
    assert result.saved is True
    assert post.called is True
    body = post.call_args.kwargs['json']
    assert body.get('session_digest') == 'deadbeef'


def test_probe_failure_degrades_open():
    """The probe can't answer (None) → send the save exactly as before."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    result, post = _run_save(inst, None)
    assert post.called is True, 'a /v1/status hiccup must never block a save'


def test_model_absent_degrades_open():
    """The model is not in the probe's uptime list → unverifiable → send as before."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    other = _residents(uptime_s=5.0, model='other-model')
    result, post = _run_save(inst, other)
    assert post.called is True, 'an unaccounted model must degrade open, not block'


def test_no_digest_skips_guard_entirely():
    """No digest → the guard never probes; the legacy digest-less (slot-0) save runs."""
    inst = _make_instance(digest=None, captured_at=None)
    with patch.object(state_ops, 'probe_resident_models') as probe, \
         patch.object(state_ops.httpx, 'post', return_value=_Resp(200)) as post, \
         patch.object(state_ops, '_cleanup_old_states'):
        result = state_ops.save_instance_state_result(inst)
    assert result.saved is True
    assert probe.called is False, 'no digest → no freshness probe'
    assert 'session_digest' not in post.call_args.kwargs['json']


def test_guard_off_sends_even_when_stale():
    """``KV_DIGEST_FRESHNESS_GUARD=0`` → byte-identical legacy: probe not even run."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    with patch.object(state_ops, 'KV_DIGEST_FRESHNESS_GUARD', False), \
         patch.object(state_ops, 'probe_resident_models') as probe, \
         patch.object(state_ops.httpx, 'post', return_value=_Resp(200)) as post, \
         patch.object(state_ops, '_cleanup_old_states'):
        result = state_ops.save_instance_state_result(inst)
    assert result.saved is True
    assert post.called is True
    assert probe.called is False, 'guard off must not probe'


def test_capture_time_unknown_degrades_open():
    """A digest with an unknown capture time (legacy) → unverifiable → send as before."""
    inst = _make_instance(captured_at=None)
    result, post = _run_save(inst, _residents(uptime_s=5.0))
    assert post.called is True, 'an unknown capture time must not block a save'


def test_non_numeric_uptime_degrades_open():
    """The 'unknown model' sentinel (uptime_s=None) → unverifiable → send as before."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    sentinel = [{'id': 'unknown model', 'uptime_s': None}]
    result, post = _run_save(inst, sentinel)
    assert post.called is True, 'a non-numeric uptime must degrade open, not block'


def test_skew_window_loads_within_tolerance_are_fresh():
    """uptime 105 → model loaded ~5 s before the capture+skew threshold → comfortably
    fresh (well inside the skew window). Uses a margin far larger than the wall-clock
    drift between the capture-time and load-time snapshots, so the case is stable."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    result, post = _run_save(inst, _residents(uptime_s=105.0))
    assert post.called is True, 'a load within the skew window is treated as fresh'


def test_just_past_skew_window_is_stale():
    """uptime 90 → model loaded ~8 s after the capture+skew threshold → clearly stale."""
    inst = _make_instance(captured_at=time.time() - 100.0)
    result, post = _run_save(inst, _residents(uptime_s=90.0))
    assert post.called is False
    assert result.status == 'skipped'


def test_breaker_suppressed_save_is_transient_not_permanent():
    """F3: a save suppressed by an ALREADY-OPEN breaker (a sibling's 409) is a transient
    window to retry, not a permanent refusal of this instance's own session."""
    inst = _make_instance(digest=None, captured_at=None)
    with patch.object(state_ops, 'save_state', return_value=None), \
         patch.object(state_ops, '_kv_save_breaker_open', return_value=True), \
         patch.object(state_ops, '_cleanup_old_states'):
        result = state_ops.save_instance_state_result(inst)
    assert result.saved is False
    assert result.status == 'failed'
    assert result.failure_kind == 'transient', 'a sibling-tripped breaker is a transient window'


def test_fresh_409_is_permanent():
    """A save that went out (breaker closed before) and tripped the breaker → permanent."""
    inst = _make_instance(digest=None, captured_at=None)
    with patch.object(state_ops, 'save_state', return_value=None), \
         patch.object(state_ops, '_kv_save_breaker_open', side_effect=[False, True]), \
         patch.object(state_ops, '_cleanup_old_states'):
        result = state_ops.save_instance_state_result(inst)
    assert result.status == 'failed'
    assert result.failure_kind == 'permanent'
