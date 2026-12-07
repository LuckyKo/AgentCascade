"""BUG_0488 — `--yolo` auto-approves user-bound approvals when Auto-Security is OFF.

When the flag is set AND Auto-Ask Security is OFF, request_user_approval must
short-circuit to (True, "") with no Telegram push, no blocking wait, and no AFK
auto-reject. With either yolo off or security on, the existing behaviour is unchanged.

Run: python -m pytest tests/test_bug0488_yolo_flag.py -n 0 -q
"""

import sys
import threading
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent_cascade.operation_manager import OperationManager
from agent_cascade.runtime_state import state as _runtime_state


class _Pool:
    """Minimal pool double: plain attrs so per-test state is isolated."""

    def __init__(self, *, auto_security, yolo_mode, supervisor=None):
        self.auto_security = auto_security
        self.yolo_mode = yolo_mode
        self.stopped = False
        if supervisor is not None:
            self.telegram_supervisor = supervisor


class _Sup:
    def __init__(self):
        self.calls = []

    def notify_user(self, message, instance_name=None, run_generation=None):
        self.calls.append({'message': message, 'instance_name': instance_name})
        return True


@pytest.fixture
def om(tmp_path):
    saved_afk = _runtime_state.afk_enabled
    saved_msg = _runtime_state.afk_message
    manager = OperationManager(base_dir=str(tmp_path / 'ws'))
    try:
        yield manager
    finally:
        _runtime_state.afk_enabled = saved_afk
        _runtime_state.afk_message = saved_msg


def _run_blocking_and_approve(om):
    """Drive the normal push+block path on a worker thread, then approve it."""
    result = {}

    def _worker():
        result['verdict'] = om.request_user_approval(
            'agent1', 'shell_cmd', {'command': 'x', 'justification': 'why'})

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    deadline = time.time() + 5
    while not om.pending and time.time() < deadline:
        time.sleep(0.01)
    assert om.pending, 'request should be pending (must not auto-approve/reject)'
    rid = next(iter(om.pending))
    om.user_approve(rid, 'ok')
    t.join(timeout=5)
    assert 'verdict' in result
    return result['verdict']


def test_yolo_on_security_off_auto_approves_without_push_or_block(om):
    om.afk_enabled = True  # AFK must be overridden too
    sup = _Sup()
    om.agent_pool = _Pool(auto_security=False, yolo_mode=True, supervisor=sup)

    start = time.time()
    ok, reason = om.request_user_approval('agent1', 'shell_cmd', {'command': 'rm -rf x'})
    elapsed = time.time() - start

    assert (ok, reason) == (True, '')
    assert elapsed < 1.0, 'yolo path must not block'
    assert sup.calls == [], 'yolo path must not push to Telegram'
    assert om.pending == {}, 'yolo path must not leave a pending request behind'


def test_yolo_off_security_off_afk_still_rejects(om):
    om.afk_enabled = True
    sup = _Sup()
    om.agent_pool = _Pool(auto_security=False, yolo_mode=False, supervisor=sup)

    ok, reason = om.request_user_approval('agent1', 'shell_cmd', {'command': 'x'})

    assert ok is False
    assert 'Auto-rejected' in reason
    assert sup.calls == []
    assert om.pending == {}


def test_yolo_off_security_off_still_pushes_and_blocks(om):
    om.afk_enabled = False
    sup = _Sup()
    om.agent_pool = _Pool(auto_security=False, yolo_mode=False, supervisor=sup)

    verdict = _run_blocking_and_approve(om)

    assert verdict[0] is True
    assert len(sup.calls) == 1, 'unchanged path must still push once'
    assert 'Approval needed' in sup.calls[0]['message']


def test_yolo_on_security_on_is_noop(om):
    """Guardrail: while Auto-Ask Security is active the advisor path is unchanged."""
    om.afk_enabled = False
    sup = _Sup()
    om.agent_pool = _Pool(auto_security=True, yolo_mode=True, supervisor=sup)

    verdict = _run_blocking_and_approve(om)

    assert verdict[0] is True
    assert sup.calls == [], 'security-on path suppresses the push (advisor vets it)'
