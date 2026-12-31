"""Tests for the ``safe`` execution_mode on shell_cmd.

A blocking shell call that frees local model RAM/VRAM around the command:
  save KV state BEFORE the security guard → unload the local model immediately
  before Popen → restore after. Degrades to plain sync when the caller's endpoint
  isn't state-save-capable.

The KV save/restore honors the existing "State KV Save/Restore" toggle
(``state_kv_save_enabled``); the model-release (``POST /v1/unload_all``) is ungated.

Mock style mirrors tests/tools/test_media_gen.py::TestMediaGenVRAM: patch
``agent_cascade.state_ops.*`` and drive a MagicMock instance carrying
``_last_endpoint_config``. The ordering test (save before approval, unload after
approval before Popen, restore after execution) is the core acceptance.
"""

import io
import threading
import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager.shell import ShellMixin
from agent_cascade.tools.custom.shell_cmd import ShellCmd, _safe_mode_violation
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.state_ops import probe_resident_models, restore_held_slot_state
from jsonschema import ValidationError

CAPABLE_EP = {
    'state_save_enabled': True,
    'api_base': 'http://127.0.0.1:1234/v1',
    'model': 'test-model',
}


# ────────────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────────────


def _make_instance(*, endpoint=CAPABLE_EP, holds_slot=True, agent_class='assistant'):
    """A stand-in AgentInstance carrying the attributes the seam reads.

    ``agent_class`` is settable because the safe-mode dispatch now refuses
    system-agent classes ('security' / 'compressor') — see TestSystemAgentNoSafe.
    """
    inst = MagicMock()
    inst.instance_name = 'agent-1'
    inst.kv_birth_ts = '20260101_000000'
    inst.agent_class = agent_class
    # Real AgentInstance uses threading.RLock (agent_instance.py:243); the seam's
    # save path re-acquires it under an outer lock, so a non-reentrant Lock would
    # deadlock in tests that drive the real save_instance_state.
    inst._state_lock = threading.RLock()
    inst._state_label = None
    inst._slot_release = (lambda: None) if holds_slot else None
    inst._last_endpoint_config = endpoint
    # Mirror tests/test_shell_cmd_auto_ram_floor.py::_make_instance: a REAL
    # _tool_warnings list + REAL _compression_lock RLock, so the production
    # _queue_tool_warning actually appends. A bare MagicMock would auto-create a
    # truthy _tool_warnings and swallow .append(), making every channel assertion
    # below vacuous (the documented footgun).
    inst._tool_warnings = []
    inst._compression_lock = threading.RLock()
    return inst


def _note(inst):
    """The [safe] note is queued onto _tool_warnings, not pre-pended to output."""
    return '\n'.join(inst._tool_warnings)


def _make_pool(*, instance, auto_security=False, kv_toggle=True, api_router=None):
    """A pool + OperationManager pair wired for the sync/safe path.

    ``settings`` is a real SimpleNamespace (not a MagicMock) so the kv_toggle gate
    reads a real bool — a bare MagicMock would auto-create a truthy attribute chain.
    """
    pool = MagicMock()
    pool.get_instance = lambda name: instance

    om = OperationManager.__new__(OperationManager)
    om.agent_pool = pool
    om.base_dir = '/tmp'
    # resolve_tool_path delegates to this; stub so cwd resolution succeeds without
    # wiring the real allowed-directory set.
    from pathlib import Path as _Path
    om._resolve_path = lambda path, mode='ro': _Path('.')
    pool.operation_manager = om

    pool.auto_security = auto_security
    pool.settings = SimpleNamespace(state_kv_save_enabled=kv_toggle)
    if api_router is not None:
        pool.api_router = api_router
    return pool, om


def _make_tool(pool):
    tool = ShellCmd()
    tool.agent_pool = pool
    return tool


def _fake_popen(order):
    """A subprocess.Popen stand-in that records 'run' for the command and completes cleanly.

    BUG_0384 added a normal-completion process-tree reap that Popen's taskkill/wmic helper
    commands (a LIST argv) after EVERY blocking command. The safe-mode command under test is
    always Popen'd as a single string (e.g. 'chcp ... & python heavy.py'). Record 'run' only
    for that command, not the reap helpers, so the order asserts stay a faithful signal of
    command-vs-save/approval/unload/restore ordering rather than counting mock helpers.
    """
    def _spawn(*a, **k):
        argv0 = a[0] if a else None
        is_reap_helper = (isinstance(argv0, (list, tuple)) and argv0
                          and str(argv0[0]).lower() in ('taskkill', 'wmic', 'tasklist'))
        if not is_reap_helper:
            order.append('run')
        proc = MagicMock()
        proc.returncode = 0
        proc.pid = 0
        proc.wait = lambda timeout=None: 0
        proc.stdout = io.StringIO()
        proc.stderr = io.StringIO()
        return proc
    return _spawn


def _timeout_popen(order):
    """A Popen stand-in whose wait() raises TimeoutExpired (the timeout path)."""
    def _spawn(*a, **k):
        order.append('run')
        proc = MagicMock()
        proc.returncode = 0
        proc.pid = 0
        proc.stdout = io.StringIO()
        proc.stderr = io.StringIO()

        def _raise_timeout(timeout=None):
            import subprocess as _sub
            raise _sub.TimeoutExpired('cmd', timeout)
        proc.wait = _raise_timeout
        return proc
    return _spawn


def _wire_approval(om, order, approved=True):
    """Replace the OperationManager's approval call with an order-recorder."""
    def _approve(**kwargs):
        order.append('approval')
        return (approved, 'ok' if approved else 'no reason needed')
    om.request_user_approval = _approve


def _wire_approval_consume(om, order, inst):
    """Like _wire_approval, but the approval also CONSUMES the in-memory state label.

    Models a system agent (Security/Compressor) that ran inside the approval window and
    did its own save→restore on the same stable label — leaving ``inst._state_label`` None
    by the time the tool's finally runs. This is exactly the condition the P1 fix must
    survive (the old consume-once path would then no-op)."""
    def _approve_and_consume(**kwargs):
        order.append('approval')
        with inst._state_lock:
            inst._state_label = None
        return (True, 'ok')
    om.request_user_approval = _approve_and_consume


def _wire_approval_capture(om, captured):
    """Like _wire_approval, but RECORDS the approval kwargs (BUG_0159).

    Used to assert what the Security gate actually receives in ``tool_args`` —
    the mode string each execution path declares for itself."""
    def _capture(**kwargs):
        captured.update(kwargs)
        return (True, 'ok')
    om.request_user_approval = _capture


def _router_held(api_base, model):
    """A pool.api_router stand-in resolving a held endpoint (for restore tests)."""
    router = SimpleNamespace()
    router.get_effective_slot_info = lambda *a, **kw: {'api_base': api_base, 'needs_slot': True}
    router.get_endpoint_chain = lambda *a, **kw: [{'api_base': api_base, 'model': model}]
    return router


def _seam_patches(order, *, save=True, unload=True, restore=True, popen=True,
                 save_factory=None, unload_factory=None, restore_factory=None,
                 popen_factory=None, probe=None, ram_probe=None):
    """Install the seam's four patches (save/unload/restore/Popen) as order-recorders.

    Each boolean opts a patch out; each ``*_factory`` overrides that patch's
    side_effect (default = append the step name to ``order``). Also zeroes the
    drain-thread join timeout in ShellMixin.execute_shell_command so the plain-sync
    path doesn't burn real sleeps — the tests assert on call ORDER, not output.
    ``probe`` feeds ``state_ops.probe_resident_models`` (BUG_0150): by default it returns
    ``None`` (unverifiable) so no test ever touches the real autoloader and the note keeps
    its pre-BUG_0150 wording; pass a value or a side_effect list to drive the guarantee check.
    Returns a contextlib.ExitStack for ``with _seam_patches(order):``.
    """
    stack = contextlib.ExitStack()
    if probe is None:
        stack.enter_context(patch('agent_cascade.state_ops.probe_resident_models', return_value=None))
    else:
        stack.enter_context(patch('agent_cascade.state_ops.probe_resident_models', side_effect=probe))
    # Safe mode samples free RAM after the restore (E2); stub it by default so unit tests
    # never hit the live autoloader /v1/status (LM Studio runs in this env). Default
    # ram_free_mb=None => no RAM advice; tests that exercise the advice pass `ram_probe`.
    stack.enter_context(patch(
        'agent_cascade.state_ops.ram_vram_pressure',
        side_effect=ram_probe or (lambda b, rf, vf: {'ram_free_mb': None, 'force_safe': False})))
    if save:
        stack.enter_context(patch(
            'agent_cascade.state_ops.save_instance_state',
            side_effect=save_factory or (lambda i, **kw: (order.append('save'), True)[1])))
    if unload:
        stack.enter_context(patch(
            'agent_cascade.state_ops.unload_all_models',
            side_effect=unload_factory or (lambda b: (order.append('unload'), True)[1])))
    if restore:
        stack.enter_context(patch(
            'agent_cascade.state_ops.restore_held_slot_state',
            # Production now passes label=instance.instance_name; accept **kw so the
            # order-recorder stub stays in lockstep with the real signature. The stub also
            # returns True: _execute_safe reads the result to write an HONEST [safe] note,
            # so a stub that returned None would make every note claim a failed
            # restore. Mirror the real helper's success return, not its call order alone.
            side_effect=restore_factory or (lambda p, i, n, **kw: (order.append('restore'), True)[1])))
    if popen:
        stack.enter_context(patch(
            'agent_cascade.operation_manager.shell.subprocess.Popen',
            side_effect=popen_factory or _fake_popen(order)))
    # Stub the cleanup/grace path (drain-thread join) so sync tests stay fast.
    stack.enter_context(patch('agent_cascade.operation_manager.shell.DRAIN_THREAD_JOIN_TIMEOUT', 0))
    return stack


# ────────────────────────────────────────────────────────────────────────────
# 1. Dispatch: 'safe' routes to _execute_safe, never to the async tracker.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeDispatch:
    def test_safe_dispatches_to_execute_safe_not_async(self):
        pool, _om = _make_pool(instance=_make_instance(), auto_security=False)
        tool = _make_tool(pool)
        with patch.object(tool, '_execute_safe', side_effect=lambda **k: 'SAFE') as m_safe, \
              patch.object(tool, '_execute_sync', side_effect=lambda **k: 'SYNC'), \
              patch.object(tool, '_launch_async', side_effect=lambda **k: 'ASYNC') as m_async:
            out = tool.call({'command': 'python heavy.py', 'justification': 'run it',
                             'execution_mode': 'safe'})
            assert out == 'SAFE'
            m_async.assert_not_called()  # async tracker never touched by an explicit safe call

    def test_control_command_with_tool_id_beats_safe(self):
        # Control-command priority: tool_id + 'safe' → control path, no VRAM calls.
        pool, _om = _make_pool(instance=_make_instance(), auto_security=False)
        tool = _make_tool(pool)
        with patch.object(tool, '_handle_control_command',
                         side_effect=lambda **k: 'CONTROL') as m_ctrl, \
              patch.object(tool, '_execute_safe', side_effect=lambda **k: 'SAFE') as m_safe:
            out = tool.call({'command': '__kill', 'tool_id': 7, 'execution_mode': 'safe'})
            assert out == 'CONTROL'
            m_safe.assert_not_called()


# ────────────────────────────────────────────────────────────────────────────
# 1b. System agents (Security advisor / Compressor) never take the safe path.
# ────────────────────────────────────────────────────────────────────────────


class TestSystemAgentNoSafe:
    def test_system_agent_safe_downgrades_to_sync(self):
        """The advisor/Compressor hold the endpoint EXCLUSIVELY while they run, so
        safe mode around THEIR command frees nothing nobody is using and destroys
        the CALLER's resident KV as collateral (the parent pays a full reload +
        reprocess for a command that costs milliseconds). 'safe' from such an instance must run plain
        sync: no _execute_safe, no save/unload/restore, no _safe_mode_kv."""
        inst = _make_instance(agent_class='security')
        # Real AgentInstance initializes this to False; a MagicMock would auto-create
        # a truthy attribute, so pin it to see that the seam never armed.
        inst._safe_mode_kv = False
        pool, _om = _make_pool(instance=inst, auto_security=False)
        # Name-sensitive lookup + the caller's real instance name: the downgrade must
        # be driven by resolving the CALLER, not by any object answering for 'unknown'.
        # ``agent_name`` on the tool is the documented _get_agent_name fallback
        # (tools/base.py:162); agent_instance_name is not in this tool's schema.
        pool.get_instance = lambda name: inst if name == 'Security_guard' else None
        tool = _make_tool(pool)
        tool.agent_name = 'Security_guard'
        with patch.object(tool, '_execute_safe', side_effect=lambda **k: 'SAFE') as m_safe, \
              patch.object(tool, '_execute_sync', side_effect=lambda **k: 'SYNC') as m_sync:
            out = tool.call({'command': 'git diff --stat', 'justification': 'inspect',
                             'execution_mode': 'safe'})
            assert out == 'SYNC', "a system agent's 'safe' call must fall through to sync"
            m_safe.assert_not_called()
            with inst._state_lock:
                assert inst._safe_mode_kv is False, 'the safe seam must not arm for a system agent'

    def test_non_system_agent_class_still_takes_safe(self):
        """Negative side of the new gate: the predicate is the system-agent SET
        ('security' / 'compressor'), not 'anything that is not assistant'. A sibling
        class — and an empty one — must keep the parent's safe path. (TestSafeDispatch
        covers the plain assistant case; the difference here is the class value.)"""
        for agent_class in ('reviewer', 'researcher', ''):
            inst = _make_instance(agent_class=agent_class)
            pool, _om = _make_pool(instance=inst, auto_security=False)
            tool = _make_tool(pool)
            with patch.object(tool, '_execute_safe', side_effect=lambda **k: 'SAFE') as m_safe, \
                  patch.object(tool, '_execute_sync', side_effect=lambda **k: 'SYNC'):
                out = tool.call({'command': 'python heavy.py', 'justification': 'run it',
                                 'execution_mode': 'safe'})
            assert out == 'SAFE', f"non-system class {agent_class!r} must keep the safe path"
            m_safe.assert_called_once()


# ────────────────────────────────────────────────────────────────────────────
# 2. Ordering (the core requirement): save → approval → unload → run → restore.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeOrdering:
    def test_ordering_save_before_guard_unload_before_popen_restore_after(self):
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False)  # non-safe cmd, no advisor
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            # A non-safe command forces the approval gate to run (is_safe=False).
            tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                               justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run', 'restore'], \
            f'save must precede the guard; unload after approval, before Popen; restore after: {order}'


# ────────────────────────────────────────────────────────────────────────────
# 2b. Approval payload (BUG_0159): the gate must see 'safe', not 'sync'.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeApprovalPayload:
    def test_safe_call_reports_execution_mode_safe_to_the_gate(self):
        """The sync and safe paths both route through ShellMixin.execute_shell_command,
        which used to HARDCODE ``'execution_mode': 'sync'`` in the approval tool_args.
        The guard then saw the justification claim safe-mode VRAM relief while the args
        said 'sync', flagged the mismatch, and rejected. Each path now declares its own
        mode; a real safe call must arrive at the gate as 'safe' with the caller's
        timeout preserved (mirrors the async path, which already serialized 'async')."""
        captured = {}
        inst = _make_instance()  # assistant class + state-save-capable endpoint
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval_capture(om, captured)

        with _seam_patches([]):
            # A non-safe command forces the approval gate to run (is_safe=False).
            out = tool.call({'command': 'python heavy.py', 'justification': 'run it',
                             'execution_mode': 'safe', 'timeout': 150})

        assert 'tool_args' in captured, f'the approval gate was never reached: {out!r}'
        assert captured['tool_args']['execution_mode'] == 'safe', \
            f"the gate must see the caller's mode, got: {captured['tool_args']}"
        assert captured['tool_args']['timeout'] == 150


# ────────────────────────────────────────────────────────────────────────────
# 3. Rejection path: no unload, no Popen, REJECTED result, label cleared.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeRejection:
    def test_rejection_no_unload_no_popen_label_cleared(self):
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=False)  # approval denied

        with _seam_patches(order), \
             patch('agent_cascade.state_ops.clear_orphaned_state_label') as m_clear:
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval']  # saved BEFORE the guard; approval ran and denied
        m_clear.assert_called_once()          # label we set is cleared (nothing to restore)
        assert result.startswith('REJECTED:')
        assert inst._tool_warnings == []  # no note queued on rejection


# ────────────────────────────────────────────────────────────────────────────
# 4. Unload-failure path: command still runs; note present. Plus hook symmetry:
#    a raise from before_execute is caught (ERROR returned) and restore still runs.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeUnloadFailure:
    def test_unload_returns_false_still_runs_with_note(self):
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        def _unload_false(base):
            order.append('unload')
            return False

        with _seam_patches(order, unload_factory=_unload_false):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run', 'restore']  # ran despite unload False
        assert inst._tool_warnings  # note queued (freed=True)

    def test_before_execute_raises_still_restores_returns_error(self):
        # before_execute is the FIRST statement inside the try in
        # ShellMixin.execute_shell_command, so its exception hits that method's except
        # (ERROR string) and this method's own finally still restores.
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        def _boom(base):
            raise RuntimeError('unload blew up')

        with _seam_patches(order, unload_factory=_boom):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        # freed was set BEFORE the POST → restore still ran; result is the ERROR string.
        assert order == ['save', 'approval', 'restore']
        assert 'ERROR: Approved but execution failed' in result


# ────────────────────────────────────────────────────────────────────────────
# 5. Timeout path: restore still called exactly once (finally semantics).
# ────────────────────────────────────────────────────────────────────────────


class TestSafeTimeout:
    def test_timeout_restore_still_called_once(self):
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order, popen_factory=_timeout_popen(order)):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=1)

        assert 'restore' in order            # finally restored despite the timeout
        assert 'timed out' in result


# ────────────────────────────────────────────────────────────────────────────
# 6. Degradation: not-capable endpoint → plain sync, zero HTTP calls.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeDegradation:
    def test_not_capable_plain_sync_no_http(self):
        order = []
        inst = _make_instance(endpoint={'state_save_enabled': False,
                                        'api_base': 'http://127.0.0.1:1234/v1',
                                        'model': 'test-model'})
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert 'save' not in order and 'unload' not in order and 'restore' not in order
        assert inst._tool_warnings == []  # degraded → no note queued

    def test_missing_instance_plain_sync_no_http(self):
        # _get_agent_name can yield 'unknown' → get_instance returns None.
        order = []
        pool, om = _make_pool(instance=None, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)
        with _seam_patches(order):
            result = tool._execute_safe(agent_name='unknown', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)
        assert 'save' not in order and 'unload' not in order and 'restore' not in order
        assert '[safe]' not in result  # no instance → no note


# ────────────────────────────────────────────────────────────────────────────
# 10. Schema: 'safe' accepted; unknown mode still rejected (BUG_0024 enum).
# ────────────────────────────────────────────────────────────────────────────


class TestSafeSchema:
    def test_unknown_mode_still_rejected(self):
        pool, _om = _make_pool(instance=_make_instance(), auto_security=False)
        tool = _make_tool(pool)
        with pytest.raises(ValidationError):
            # 'bogus' is not in the enum → BaseTool's jsonschema validation rejects it.
            tool.call({'command': 'ls', 'justification': 'x', 'execution_mode': 'bogus'})


# ────────────────────────────────────────────────────────────────────────────
# 11. Advisor-suppression wiring: save gated, unload ungated.
# ────────────────────────────────────────────────────────────────────────────


class TestAdvisorSuppression:
    def test_advisor_on_suppresses_save_but_unload_still_runs(self):
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=True)  # advisor will run
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            # Non-safe command + auto_security=True → advisor_will_run True.
            tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                               justification='run it', cwd='.', timeout=None)

        assert 'save' not in order     # save suppressed (advisor owns the KV)
        assert order == ['approval', 'unload', 'run', 'restore']  # unload ungated

    def test_advisor_off_saves_normally(self):
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)
        with _seam_patches(order):
            tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                               justification='run it', cwd='.', timeout=None)
        assert order == ['save', 'approval', 'unload', 'run', 'restore']


# ────────────────────────────────────────────────────────────────────────────
# 12. Safe mode forces KV save/restore ON regardless of the (default-off) checkpoint toggle.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeModeForcesKvOn:
    def test_toggle_off_still_saves_and_restores(self):
        """THE point of safe mode: it reuses the KV save/restore logic but ORs in a
        per-instance override (_safe_mode_kv) so it runs even when the "State KV Save/Restore"
        checkpoint toggle is OFF (its default). With auto_security=False the tool does its own
        save + restore; with the toggle off the OLD behavior was to skip both and cold-reload —
        now it must still save, unload, and restore."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False, kv_toggle=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        # Save + restore both run despite the toggle being off (safe-mode override).
        assert order == ['save', 'approval', 'unload', 'run', 'restore']
        # The notification no longer mentions a cold reload — safe mode always restores.
        assert 'KV state restored after' in _note(inst)
        # The per-instance override is cleared once the command window closes.
        with inst._state_lock:
            assert inst._safe_mode_kv is False


# ────────────────────────────────────────────────────────────────────────────
# 14. Restore eviction-safety: no slot held / unresolvable endpoint → skip + clear.
# ────────────────────────────────────────────────────────────────────────────


class TestRestoreEvictionSafety:
    def test_no_held_endpoint_skips_restore_and_clears_label(self):
        # Real restore_held_slot_state runs; resolution fails → no state/load, label cleared.
        inst = _make_instance(holds_slot=True)
        with inst._state_lock:
            inst._state_label = 'agent-1'
        pool, _om = _make_pool(instance=inst, auto_security=False)

        def _clear_label(i, n):
            with i._state_lock:
                i._state_label = None

        with patch('agent_cascade.state_ops.resolve_held_endpoint', return_value=None), \
             patch('agent_cascade.state_ops.restore_instance_state') as m_restore, \
             patch('agent_cascade.state_ops.clear_orphaned_state_label', side_effect=_clear_label) as m_clear:
            ok = restore_held_slot_state(pool, inst, 'agent-1')

        assert ok is False
        m_restore.assert_not_called()   # never load onto an unowned endpoint
        m_clear.assert_called_once()    # orphaned label cleared
        with inst._state_lock:
            assert inst._state_label is None  # the clear actually ran (not a no-op mock)


# ────────────────────────────────────────────────────────────────────────────
# 16. Capability gate, no fixed ports: a non-1234/9123 port must NOT block.
# ────────────────────────────────────────────────────────────────────────────


class TestCapabilityGateNoPorts:
    def test_non_legacy_port_still_saves_unloads_restores(self):
        order = []
        ep = {'state_save_enabled': True, 'api_base': 'http://127.0.0.1:9124/v1', 'model': 'x'}
        inst = _make_instance(endpoint=ep)
        pool, om = _make_pool(instance=inst, auto_security=False,
                              api_router=_router_held('http://127.0.0.1:9124/v1', 'x'))
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                               justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run', 'restore']


# ────────────────────────────────────────────────────────────────────────────
# 17. Shared-helper extraction: engine methods delegate to the state_ops helpers.
# ────────────────────────────────────────────────────────────────────────────


class TestEngineDelegates:
    def test_engine_resolve_delegates_to_state_ops(self):
        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.pool = SimpleNamespace(api_router=_router_held('http://127.0.0.1:1234/v1', 'model-A'))
        inst = _make_instance()

        with patch('agent_cascade.state_ops.resolve_held_endpoint',
                   return_value={'api_base': 'http://127.0.0.1:1234/v1', 'model': 'model-A'}) as m:
            out = engine._resolve_held_endpoint(inst)
        m.assert_called_once()
        assert out == {'api_base': 'http://127.0.0.1:1234/v1', 'model': 'model-A'}

    def test_engine_restore_delegates_to_state_ops(self):
        engine = ExecutionEngine.__new__(ExecutionEngine)
        engine.pool = SimpleNamespace(api_router=_router_held('http://127.0.0.1:1234/v1', 'model-A'))
        inst = _make_instance()
        with patch('agent_cascade.state_ops.restore_held_slot_state', return_value=True) as m:
            out = engine._restore_held_slot_state(inst, 'agent-1')
        m.assert_called_once()
        assert out is True

    def test_engine_clear_delegates_to_state_ops(self):
        # _clear_orphaned_state_label is a @staticmethod — bound/called with no self.
        inst = _make_instance()
        with patch('agent_cascade.state_ops.clear_orphaned_state_label') as m:
            ExecutionEngine._clear_orphaned_state_label(inst, 'agent-1')
        m.assert_called_once()


# ────────────────────────────────────────────────────────────────────────────
# 18. Stable-label restore (the P1 fix). The suite above patches
#     restore_instance_state / save_instance_state / restore_held_slot_state, so it
#     asserts call ORDER, never EFFECT — a patched restore "runs" even when the real
#     one returns False with no request. These tests patch ONLY the HTTP layer
#     (state_ops.save_state / state_ops.restore_state) and drive the real save/restore,
#     asserting a state/load is actually issued for the stable label after the unload.
# ────────────────────────────────────────────────────────────────────────────


def _http_seam(order, *, restore_factory=None, save_factory=None):
    """Patch ONLY the HTTP layer (save_state / restore_state / unload_all_models / Popen)
    for a real-label-lifecycle test, so the real save/restore bookkeeping runs.

    ``restore_factory(api_base, model, label) -> bool`` records each state/load; when
    omitted it defaults to a recorder that appends the label and returns True. Returns an
    ExitStack — use as ``with _http_seam(order, ...) as stack: tool._execute_safe(...)``.
    """
    restore_calls = []

    def _record_restore(api_base, model, lbl):
        restore_calls.append(lbl)  # always record the label that was requested
        if restore_factory is not None:
            return restore_factory(api_base, model, lbl)
        return True

    stack = contextlib.ExitStack()
    stack.enter_context(patch('agent_cascade.state_ops.probe_resident_models', return_value=None))
    stack.enter_context(patch('agent_cascade.state_ops.restore_state', side_effect=_record_restore))
    if save_factory is not None:
        stack.enter_context(patch('agent_cascade.state_ops.save_state', side_effect=save_factory))
    else:
        stack.enter_context(patch('agent_cascade.state_ops.save_state', return_value='agent-1'))
    stack.enter_context(patch('agent_cascade.state_ops.unload_all_models',
                              side_effect=lambda b: (order.append('unload'), True)[1]))
    stack.enter_context(patch('agent_cascade.operation_manager.shell.subprocess.Popen',
                              side_effect=_fake_popen(order)))
    stack.enter_context(patch('agent_cascade.operation_manager.shell.DRAIN_THREAD_JOIN_TIMEOUT', 0))
    return stack, restore_calls


class TestSafeStableLabelRestore:
    def test_advisor_consumes_label_restore_still_issued(self):
        """THE regression for this exact bug. With auto_security=True the Security
        advisor owns the KV on the SAME label and consumes _state_label inside the
        approval window before the unload. The old finally then no-ops (no state/load).
        With the P1 fix the finally restores by the stable label, so a state/load IS
        issued after the unload. We model the advisor's net effect: _state_label set
        then consumed (None) during the approval window."""
        order = []
        inst = _make_instance()
        # Model the advisor having saved the caller's KV under the stable label.
        with inst._state_lock:
            inst._state_label = 'agent-1'
        pool, om = _make_pool(instance=inst, auto_security=True,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)

        # Approval recorder also simulates the advisor's restore consuming the label.
        _wire_approval_consume(om, order, inst)

        stack, restore_calls = _http_seam(order)
        with stack:
            tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                               justification='run it', cwd='.', timeout=None)

        # Advisor path suppresses the tool's own save; unload still runs.
        assert 'save' not in order
        assert order == ['approval', 'unload', 'run']
        # THE FIX: a state/load IS issued after the unload, for the stable label,
        # even though _state_label was None at the finally.
        assert restore_calls, 'restore_state must be issued after the unload (P1 fix)'
        assert all(lbl == 'agent-1_20260101_000000' for lbl in restore_calls), \
            f'restore must target the stable label: {restore_calls}'
        # The label was consumed (None) at the finally — proving the old path would no-op.
        with inst._state_lock:
            assert inst._state_label is None

    def test_stable_label_restore_when_label_consumed_mid_window(self):
        """auto_security=False → the tool's own save runs (real save_instance_state,
        only save_state HTTP patched). The approval recorder consumes the label mid-window.
        The finally must still restore by the stable label, not the cleared _state_label."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)

        _wire_approval_consume(om, order, inst)

        def _save_http(api_base, model, name, label=None):
            order.append('save')
            return label if label is not None else name  # stamped label flows into _state_label

        stack, restore_calls = _http_seam(order, save_factory=_save_http)
        with stack:
            tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                               justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run']
        assert restore_calls == ['agent-1_20260101_000000'], \
            f'restore_state must use the stable label: {restore_calls}'

    def test_stale_or_absent_file_no_exception_escapes_finally(self):
        """restore_state returns False (file absent/stale) → the finally must not raise;
        _execute_safe still returns a string; the label is cleared (no retry storm)."""
        order = []
        inst = _make_instance()
        with inst._state_lock:
            inst._state_label = 'agent-1'
        pool, om = _make_pool(instance=inst, auto_security=True,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)

        _wire_approval_consume(om, order, inst)

        stack, restore_calls = _http_seam(order, restore_factory=lambda a, m, l: False)  # file absent/stale
        with stack:
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert restore_calls == ['agent-1_20260101_000000']  # restore attempted with the stable label
        assert isinstance(result, str)        # no exception escaped the finally
        with inst._state_lock:
            assert inst._state_label is None  # cleared on failure (no retry storm)

    def test_toggle_off_still_issues_state_load(self):
        """EFFECT guard for the safe-mode override. With "State KV Save/Restore" OFF (the
        default) the OLD behavior was to skip save/restore and cold-reload — but safe mode
        reuses that logic forced ON via _safe_mode_kv, so a state/load IS issued after the
        unload despite the toggle being off. We patch ONLY the HTTP layer and assert the
        real restore_state is called for the stable label. Unload stays ungated."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False, kv_toggle=False,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        # Pass a save_factory that records 'save' so the save side is observed (the default
        # _http_seam save stub is a silent no-op that would make the save assertion vacuous).
        def _recording_save(api_base, model, instance_name, label=None):
            order.append('save')
            return label if label is not None else instance_name

        stack, restore_calls = _http_seam(order, save_factory=_recording_save)
        with stack:
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        # Save + unload + run all happen despite the toggle being off (safe-mode override).
        assert order == ['save', 'approval', 'unload', 'run']
        # THE GUARD: a state/load IS issued for the stable label even with the toggle off —
        # this is what the old kv_toggle-gated path suppressed (restore_calls would be []).
        assert restore_calls == ['agent-1_20260101_000000'], \
            f'safe mode must issue a state/load despite the toggle being off: {restore_calls}'
        assert 'KV state restored after' in _note(inst)  # no cold-reload branch anymore


# ────────────────────────────────────────────────────────────────────────────
# 19. A FAILED save must not be followed by a restore: loading a ~56-minute-old
#     snapshot would report success against stale KV. The unload still happens:
#     RAM was the trigger, and memory safety wins over KV preservation.
#     The [safe] note must likewise describe what actually ran — never claim a
#     restore that did not run or did not succeed.
# ────────────────────────────────────────────────────────────────────────────


class TestSaveFailureGate:
    def test_failed_save_skips_restore_and_note_says_no_restore(self):
        """save_instance_state returns False → no restore, and the note says so."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        def _save_fails(i, **kw):
            order.append('save')
            return False  # save timed out / returned non-200

        with _seam_patches(order, save_factory=_save_fails,
                          restore_factory=lambda p, i, n, **kw: order.append('restore')):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run'], \
            f'no restore may run after a failed save: {order}'
        assert 'KV state restored after' not in _note(inst), \
            'must not claim a restore that never ran'
        assert 'KV state save failed, no restore attempted' in _note(inst)

    def test_successful_save_still_restores(self):
        """Unchanged happy path: a real save → the stable-label restore still runs."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run', 'restore']
        assert 'KV state restored after' in _note(inst)

    def test_advisor_path_is_not_gated_on_the_tools_own_save(self):
        """auto_security=True → the tool never saved (saved stays False), but the
        ADVISOR owns the save on the same label and its state FILE survives, so the
        stable-label restore must still run (the P1 fix must not regress)."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=True,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert 'save' not in order  # save suppressed: the advisor owns the KV
        assert order == ['approval', 'unload', 'run', 'restore']
        assert 'KV state restored after' in _note(inst)

    def test_restore_ran_but_failed_note_says_cold(self):
        """restore_held_slot_state returns False (file absent / endpoint moved) →
        the note must NOT claim a restore."""
        order = []
        inst = _make_instance()
        pool, om = _make_pool(instance=inst, auto_security=False,
                              api_router=_router_held(CAPABLE_EP['api_base'], CAPABLE_EP['model']))
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order, restore_factory=lambda p, i, n, **kw: (order.append('restore'), False)[1]):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert order == ['save', 'approval', 'unload', 'run', 'restore']
        assert 'KV state restored after' not in _note(inst)
        assert 'KV state could NOT be restored' in _note(inst)

    def test_not_capable_no_note_at_all(self):
        """Nothing was unloaded → no [safe] note whatsoever (case c)."""
        order = []
        inst = _make_instance(endpoint={'state_save_enabled': False,
                                        'api_base': 'http://127.0.0.1:1234/v1', 'model': 'test-model'})
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        with _seam_patches(order):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert 'unload' not in order
        assert inst._tool_warnings == []  # no note queued


# ────────────────────────────────────────────────────────────────────────────
# 20. BUG_0150: the unload is a ONE-SHOT action — verify the "cards are free"
#     guarantee instead of asserting it. A concurrent session (supervisor, peer
#     agent) can reload the model mid-command; the old note still claimed
#     "unloaded before the command" and the run's rows silently degraded.
# ────────────────────────────────────────────────────────────────────────────


class TestSafeModeGuaranteeVerification:
    def _run(self, order, *, probe):
        inst = _make_instance()
        self.inst = inst          # exposed so assertions can read the queued [safe] note
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)
        with _seam_patches(order, probe=probe):
            return tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                      justification='run it', cwd='.', timeout=None)

    def test_probes_straddle_the_command_before_the_restore(self):
        order = []

        def _probe(base):
            order.append('probe')
            return None

        result = self._run(order, probe=_probe)

        # Snapshot before the unload (what are we freeing?), baseline right after the unload,
        # re-check when the command returns, and both post-unload probes BEFORE the restore
        # (the restore loads our own model — it must not be mistaken for a concurrent reload).
        assert order == ['save', 'approval', 'probe', 'unload', 'probe', 'run', 'probe',
                         'restore'], order
        # Unverifiable → claim nothing either way, and keep the legacy wording.
        assert 'verified free' not in _note(self.inst)
        assert 'WARNING' not in _note(self.inst)
        assert 'KV state restored after' in _note(self.inst)

    def test_verified_clean_states_the_cards_were_free(self):
        result = self._run([], probe=[[], [], []])

        assert 'were verified free' in _note(self.inst)
        assert 'WARNING' not in _note(self.inst)

    def test_still_resident_after_unload_reports_never_free(self):
        resident = [{'id': 'qwen3.8-flash-next-coder-iq3_xxs', 'uptime_s': 900.0}]
        result = self._run([], probe=[[], resident, resident])

        assert '[safe] WARNING:' in _note(self.inst)
        assert 'were still resident right after the pre-command unload' in _note(self.inst)
        assert 'qwen3.8-flash-next-coder-iq3_xxs' in _note(self.inst)
        assert 'VOID' in _note(self.inst)

    def test_reload_mid_command_reports_a_violation(self):
        # BUG_0153 shape: the model safe mode freed comes back mid-command → real contention.
        # uptime_s=None exercises the conservative fallback: no uptime info → cannot distinguish
        # start-load from mid-run → VOID.
        caller_model = [{'id': 'test-model', 'uptime_s': 1200.0}]
        result = self._run([], probe=[caller_model, [],
                                      [{'id': 'test-model', 'uptime_s': None}]])

        assert '[safe] WARNING:' in _note(self.inst)
        assert 'resident again when the command finished' in _note(self.inst)
        assert 'test-model' in _note(self.inst)
        assert 'VOID' in _note(self.inst)

    def test_command_own_model_load_is_not_a_violation(self):
        # BUG_0161: the harness JIT-loads a DIFFERENT model than the caller's session holds.
        # That is the command's own load, not contention, and must not void the run.
        caller_model = [{'id': 'qwen3.8-flash-next-coder-iq1_m', 'uptime_s': 1200.0}]
        result = self._run([], probe=[caller_model, [],
                                      [{'id': 'Qwen3.8-27B-ninfer', 'uptime_s': 60.0}]])

        assert '[safe] NOTE:' in _note(self.inst)
        assert '[safe] WARNING:' not in _note(self.inst)
        assert 'VOID' not in _note(self.inst)
        assert "command's own load" in _note(self.inst)
        assert 'Qwen3.8-27B-ninfer' in _note(self.inst)

    def test_unknown_freed_set_downgrades_to_note_not_void(self):
        # BUG_0161 fallback: the pre-unload snapshot is unreadable, so self-load cannot be
        # distinguished from contention. Say so — do not assert a VOID.
        result = self._run([], probe=[None, [], [{'id': 'some-model', 'uptime_s': 60.0}]])

        assert '[safe] NOTE:' in _note(self.inst)
        assert '[safe] WARNING:' not in _note(self.inst)
        assert 'VOID' not in _note(self.inst)
        assert 'cannot be attributed' in _note(self.inst)

    def test_degraded_endpoint_never_probes(self):
        order = []
        inst = _make_instance(endpoint={'state_save_enabled': False,
                                        'api_base': 'http://127.0.0.1:1234/v1',
                                        'model': 'test-model'})
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)

        def _probe(base):
            order.append('probe')
            return []

        with _seam_patches(order, probe=_probe):
            result = tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                        justification='run it', cwd='.', timeout=None)

        assert 'probe' not in order  # nothing was unloaded → nothing to verify
        assert inst._tool_warnings == []  # no note queued


class TestSafeModeViolationClassifier:
    """The pure classifier behind the note — no I/O, no timing (BUG_0150)."""

    def test_unknown_probe_makes_no_claim(self):
        assert _safe_mode_violation(None, [], 10) == ('unknown', '')
        assert _safe_mode_violation([], None, 10) == ('unknown', '')

    def test_clean_run(self):
        assert _safe_mode_violation([], [], 110) == (None, '')

    def test_still_resident_wins_over_the_reload_case(self):
        kind, text = _safe_mode_violation(
            [{'id': 'm', 'uptime_s': 5}], [{'id': 'm', 'uptime_s': 200}], 110)
        assert kind == 'resident_at_start'
        assert 'were still resident right after' in text
        assert 'T+' not in text

    def test_reload_time_comes_from_the_model_uptime(self):
        # Loaded 20 s ago while the command has been running 110 s → it came back at T+90s.
        # BUG_0161: only a model safe mode FREED counts as a reload.
        kind, text = _safe_mode_violation(
            [], [{'id': 'm', 'uptime_s': 20}], 110, unloaded_models=[{'id': 'm', 'uptime_s': 500}])
        assert kind == 'reloaded'
        assert 'T+90s' in text

    def test_missing_uptime_falls_back_to_a_time_free_warning(self):
        kind, text = _safe_mode_violation(
            [], [{'id': 'm', 'uptime_s': None}], 110, unloaded_models=[{'id': 'm', 'uptime_s': None}])
        assert kind == 'reloaded'
        assert 'T+' not in text
        assert 'resident again when the command finished' in text

    def test_model_never_freed_is_the_commands_own_load_not_a_violation(self):
        # BUG_0161: the caller held 'caller', the command JIT-loaded 'ninfer'.
        kind, text = _safe_mode_violation(
            [], [{'id': 'ninfer', 'uptime_s': 10}], 60,
            unloaded_models=[{'id': 'caller', 'uptime_s': 900}], owner_model='caller')
        assert kind == 'self_loaded'
        assert 'VOID' not in text
        assert "command's own load" in text
        assert 'ninfer' in text

    def test_caller_model_reload_still_wins_over_a_self_load(self):
        kind, text = _safe_mode_violation(
            [], [{'id': 'caller', 'uptime_s': 10}, {'id': 'ninfer', 'uptime_s': 10}], 60,
            unloaded_models=[{'id': 'caller', 'uptime_s': 900}], owner_model='caller')
        assert kind == 'reloaded'
        assert 'VOID' in text
        assert 'caller' in text
        assert 'ninfer' not in text  # only the freed model is named as the contended one

    def test_owner_model_alone_still_detects_its_reload(self):
        kind, _text = _safe_mode_violation(
            [], [{'id': 'caller', 'uptime_s': 10}], 60, owner_model='caller')
        assert kind == 'reloaded'

    def test_unknown_freed_set_is_unattributed_not_void(self):
        kind, text = _safe_mode_violation([], [{'id': 'm', 'uptime_s': 10}], 60)
        assert kind == 'unattributed_load'
        assert 'VOID' not in text
        assert 'cannot be attributed' in text

    def test_unnamed_model_is_never_claimed_as_a_self_load(self):
        kind, text = _safe_mode_violation(
            [], [{'id': 'unknown model', 'uptime_s': None}], 60,
            unloaded_models=[{'id': 'caller', 'uptime_s': 900}], owner_model='caller')
        assert kind == 'unattributed_load'
        assert 'VOID' not in text

    def test_start_load_uptime_spans_command_is_not_void(self):
        # BUG_0161: freed model 'm' was (re)loaded at command start by the command's own
        # on-demand (JIT) autoloader. uptime 238s ≈ elapsed 240s → start-load, NOT concurrent.
        kind, text = _safe_mode_violation(
            [], [{'id': 'm', 'uptime_s': 238.0}], 240.0,
            unloaded_models=[{'id': 'm', 'uptime_s': 10.0}])
        assert kind == 'command_loaded'
        assert 'VOID' not in text
        assert 'on-demand load' in text

    def test_mid_run_load_still_voids(self):
        # uptime 140s < elapsed 240s - tolerance 5s → loaded mid-run by a concurrent session.
        kind, text = _safe_mode_violation(
            [], [{'id': 'm', 'uptime_s': 140.0}], 240.0,
            unloaded_models=[{'id': 'm', 'uptime_s': 10.0}])
        assert kind == 'reloaded'
        assert 'VOID' in text

    def test_short_command_always_voids_conservatively(self):
        # elapsed 4s <= tolerance 5s → the start-load discrimination is inactive;
        # any freed model that came back is a conservative VOID.
        kind, text = _safe_mode_violation(
            [], [{'id': 'm', 'uptime_s': 1.0}], 4.0,
            unloaded_models=[{'id': 'm', 'uptime_s': 10.0}])
        assert kind == 'reloaded'
        assert 'VOID' in text


class TestProbeResidentModels:
    """state_ops.probe_resident_models — the residency probe behind the BUG_0150 check.

    Reads the same /v1/status body as probe_memory_status; `uptime_models[].uptime_s` is what
    lets the caller tell "never unloaded" from "reloaded mid-command".
    """

    def test_returns_loaded_models_with_their_uptime(self):
        status = {'models_loaded': 1,
                  'uptime_models': [{'id': 'qwen3.8-flash', 'uptime_s': 12.5, 'last_used_s_ago': 1.0}]}
        with patch('agent_cascade.state_ops.probe_memory_status', return_value=status):
            assert probe_resident_models('http://127.0.0.1:1234/v1') == [
                {'id': 'qwen3.8-flash', 'uptime_s': 12.5}]

    def test_empty_list_when_nothing_is_loaded(self):
        with patch('agent_cascade.state_ops.probe_memory_status',
                   return_value={'models_loaded': 0, 'uptime_models': []}):
            assert probe_resident_models('http://127.0.0.1:1234/v1') == []

    def test_none_when_the_endpoint_cannot_report_residency(self):
        # Foreign/older server: a status body with no `models_loaded` must never be read as "free".
        with patch('agent_cascade.state_ops.probe_memory_status',
                   return_value={'ram': {}, 'gpus': []}):
            assert probe_resident_models('http://127.0.0.1:1234/v1') is None
        with patch('agent_cascade.state_ops.probe_memory_status', return_value=None):
            assert probe_resident_models('http://127.0.0.1:1234/v1') is None

    def test_count_without_per_model_detail_is_still_a_violation(self):
        with patch('agent_cascade.state_ops.probe_memory_status', return_value={'models_loaded': 2}):
            assert probe_resident_models('http://127.0.0.1:1234/v1') == [
                {'id': 'unknown model', 'uptime_s': None}]

    def test_non_dict_body_degrades_to_none(self):
        with patch('agent_cascade.state_ops.probe_memory_status', return_value=['not', 'a', 'status']):
            assert probe_resident_models('http://127.0.0.1:1234/v1') is None


class TestUnloadFailureIsNotClaimedAsUnloaded:
    """BUG_0152: the autoloader answers 500 and keeps the model tracked when it cannot verify
    the tree drain. Reporting that as "unloaded before the command" is a false claim — the
    2026-10-25 incident had exactly that (500 at 08:20:56, model still tracked, reloaded by
    the loader at 08:21:04 straight into a running GPU test)."""

    def _run(self, order, *, unload_factory, probe):
        inst = _make_instance()
        self.inst = inst          # exposed so assertions can read the queued [safe] note
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)
        with _seam_patches(order, unload_factory=unload_factory, probe=probe):
            return tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                      justification='run it', cwd='.', timeout=None)

    def test_failed_unload_with_unverifiable_residency_is_a_warning_not_a_claim(self):
        order = []
        result = self._run(order, unload_factory=lambda b: (order.append('unload'), False)[1],
                           probe=None)

        assert order == ['save', 'approval', 'unload', 'run', 'restore']  # still ran
        assert 'unloaded before the command' not in _note(self.inst)
        assert 'verified free' not in _note(self.inst)
        assert '[safe] WARNING: the pre-command unload FAILED' in _note(self.inst)
        assert 'VOID' in _note(self.inst)

    def test_failed_unload_but_verified_free_still_states_the_guarantee(self):
        # The probe is stronger evidence than the POST result: a failed unload whose cards are
        # observably empty is a clean run, not a warning.
        order = []
        result = self._run(order, unload_factory=lambda b: (order.append('unload'), False)[1],
                           probe=[[], [], []])

        assert 'were verified free' in _note(self.inst)
        assert 'WARNING' not in _note(self.inst)

    def test_failed_unload_with_resident_models_names_the_failure_too(self):
        resident = [{'id': 'qwen3.8-flash-next-coder-iq3_xxs', 'uptime_s': 900.0}]
        order = []
        result = self._run(order, unload_factory=lambda b: (order.append('unload'), False)[1],
                           probe=[[], resident, resident])

        assert '[safe] WARNING:' in _note(self.inst)
        assert 'were still resident right after the pre-command unload' in _note(self.inst)
        assert 'the pre-command unload request itself failed' in _note(self.inst)
        assert 'VOID' in _note(self.inst)

    def test_unload_that_raises_is_also_not_claimed(self):
        order = []

        def _boom(base):
            order.append('unload')
            raise RuntimeError('socket exploded')

        result = self._run(order, unload_factory=_boom, probe=None)

        assert 'unloaded before the command' not in _note(self.inst)
        assert 'the pre-command unload FAILED' in _note(self.inst)
        assert 'ERROR: Approved but execution failed' in result

class TestSafeModeWarningChannel:
    """The [safe] note now travels on ``_tool_warnings``, not the command output (§6.2).

    Every assertion below reads the queue via ``_note``/``inst._tool_warnings``; the
    command string is asserted *clean*. ``_seam_patches`` default-stubs
    ``ram_vram_pressure`` (``ram_free_mb=None``) so these run hermetic — tests that
    exercise the RAM advice pass an explicit ``ram_probe``.
    """

    # probe side_effect recipes (pre-unload, post-unload, post-command):
    _CLEAN = ([{'id': 'test-model', 'uptime_s': 1200.0}], [], [])            # freed, stayed free
    _RELOAD = ([{'id': 'test-model', 'uptime_s': 1200.0}], [],
               [{'id': 'test-model', 'uptime_s': None}])                     # freed, back mid-command

    def _tool(self, inst):
        order = []
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=True)
        return tool, order

    @staticmethod
    def _safe(tool):
        return tool._execute_safe(agent_name='agent-1', command='python heavy.py',
                                  justification='run it', cwd='.', timeout=None)

    def test_verified_clean_note_queued_not_prepended(self):
        # Core of the change: clean output, exactly one queue entry with both durations + KV truth.
        inst = _make_instance()
        tool, order = self._tool(inst)
        with _seam_patches(order, probe=list(self._CLEAN)):
            result = self._safe(tool)
        assert not result.startswith('[safe]')
        assert 'KV state restored after' not in result          # no longer part of the body
        assert len(inst._tool_warnings) == 1
        entry = inst._tool_warnings[0]
        assert 'were verified free' in entry
        assert 'Safe mode cost' in entry and 's total' in entry  # total_s is reported
        assert 'KV state restored after' in entry

    def test_rejection_queues_no_warning(self):
        # Mirror of the rejection case: nothing freed → nothing queued.
        inst = _make_instance()
        order = []
        pool, om = _make_pool(instance=inst, auto_security=False)
        tool = _make_tool(pool)
        _wire_approval(om, order, approved=False)
        with _seam_patches(order):
            result = self._safe(tool)
        assert result.startswith('REJECTED:')
        assert inst._tool_warnings == []

    def test_total_cost_brackets_the_command_window(self):
        # The KV re-warm (the expensive half, previously measured nowhere) must count
        # in total_s but NOT in elapsed — assert both render and total > elapsed.
        import re as _re
        import time as _time
        inst = _make_instance()
        tool, order = self._tool(inst)

        def _slow_restore(p, i, n, **kw):
            order.append('restore')
            _time.sleep(0.20)
            return True

        with _seam_patches(order, probe=list(self._CLEAN), restore_factory=_slow_restore):
            self._safe(tool)
        note = _note(inst)
        elapsed = float(_re.search(r'window \((\d+\.\d+)s\)', note).group(1))
        total = float(_re.search(r'cost (\d+\.\d+)s total', note).group(1))
        assert total > elapsed
        assert total - elapsed >= 0.15   # the 0.20s re-warm is counted in total, not elapsed

    def test_ram_advice_only_below_pool_settings_floor(self):
        # The floor must come from pool.settings (single source of truth), not a hard-coded 4096:
        # the same 3000 MB is quiet under a 1000 floor but warns under a 4096 floor.
        cases = [(2000, 4096, True), (12000, 4096, False), (None, 4096, False),
                 (3000, 1000, False), (3000, 4096, True)]
        for ram_free, floor, expected in cases:
            inst = _make_instance()
            tool, order = self._tool(inst)
            tool.agent_pool.settings = SimpleNamespace(
                state_kv_save_enabled=True,
                safe_mode_auto_ram_floor_mb=floor, safe_mode_auto_vram_floor_mb=512)
            with _seam_patches(order, probe=list(self._CLEAN),
                               ram_probe=lambda b, rf, vf, r=ram_free: {
                                   'ram_free_mb': r, 'force_safe': False}):
                self._safe(tool)
            has_advice = 'Free system RAM is low' in _note(inst)
            assert has_advice is expected, \
                f'ram_free={ram_free} floor={floor}: advice={has_advice} expected={expected}'

    def test_ram_probe_failure_degrades_to_no_advice(self):
        # Unverifiable RAM: the note is still delivered, just without advice — and no exception.
        inst = _make_instance()
        tool, order = self._tool(inst)
        with _seam_patches(order, probe=list(self._CLEAN),
                           ram_probe=lambda b, rf, vf: {'ram_free_mb': None, 'force_safe': False}):
            self._safe(tool)
        assert len(inst._tool_warnings) == 1
        assert 'KV state restored after' in _note(inst)
        assert 'Free system RAM is low' not in _note(inst)

    def test_two_violation_runs_both_queued_distinct_durations(self):
        # Two identical violations in one drain cycle: identical heads used to be byte-for-byte
        # equal and the dedup guard (path_security.py:72) silently dropped the second. Putting
        # total_s in the head makes them distinct, so both arrive and the tax is counted twice.
        import time as _time
        inst = _make_instance()
        tool, order = self._tool(inst)
        with _seam_patches(order, probe=list(self._RELOAD)):
            self._safe(tool)

        def _slow(order):
            def _spawn(*a, **k):
                order.append('run')
                _time.sleep(0.20)
                proc = MagicMock()
                proc.returncode = 0
                proc.pid = 0
                proc.wait = lambda timeout=None: 0
                proc.stdout = io.StringIO()
                proc.stderr = io.StringIO()
                return proc
            return _spawn

        with _seam_patches(order, probe=list(self._RELOAD), popen_factory=_slow(order)):
            self._safe(tool)
        warnings = [w for w in inst._tool_warnings if '[safe] WARNING:' in w]
        assert len(inst._tool_warnings) == 2, inst._tool_warnings
        assert len(warnings) == 2

    def test_note_lands_on_pool_get_instance_by_name(self):
        # The queue is addressed by agent_name and resolved via pool.get_instance — assert it
        # lands on the right instance and nowhere else (guards object-vs-name confusion).
        target = _make_instance()
        decoy = _make_instance()
        order = []
        pool = MagicMock()
        pool.get_instance = lambda name: {'agent-1': target, 'agent-2': decoy}[name]
        om = OperationManager.__new__(OperationManager)
        om.agent_pool = pool
        om.base_dir = '/tmp'
        from pathlib import Path as _Path
        om._resolve_path = lambda path, mode='ro': _Path('.')
        pool.operation_manager = om
        pool.auto_security = False
        pool.settings = SimpleNamespace(state_kv_save_enabled=True)
        tool = ShellCmd()
        tool.agent_pool = pool
        _wire_approval(om, order, approved=True)
        with _seam_patches(order, probe=list(self._CLEAN)):
            self._safe(tool)
        assert len(target._tool_warnings) == 1
        assert decoy._tool_warnings == []


# ────────────────────────────────────────────────────────────────────────────
# 14. BUG_0603 — the catch-all except must carry a real diagnostic.
#
# The old handler returned f"ERROR: Approved but execution failed: {str(e)}" —
# when str(e) is empty (e.g. MemoryError while joining a multi-GB output
# stream) that collapsed to a bare colon: no exit code, no output, no guard.
# These tests guard BOTH sides: the normal non-zero-exit path (already good,
# must stay untouched) and the catch-all except (now enriched by
# ShellMixin._shell_failure_diagnostic).
# ────────────────────────────────────────────────────────────────────────────


class _DiagFakeProc:
    """Minimal Popen stand-in: pipes drain cleanly, wait() returns the fixed rc."""

    def __init__(self, *, stdout='', stderr='', returncode=0):
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO(stderr)
        self.returncode = returncode
        self.pid = 4242

    def wait(self, timeout=None):
        return self.returncode


def _make_diag_om(monkeypatch, popen_side_effect):
    """Real ShellMixin.execute_shell_command with ONLY the OS transport faked
    (mirrors tests/test_bug_0425_dry_run_preview.py::_make_shell_om)."""
    import agent_cascade.operation_manager.shell as shell_mod
    om = OperationManager.__new__(OperationManager)
    om.base_dir = '/tmp'
    om.agent_pool = MagicMock()
    monkeypatch.setattr(shell_mod, 'ON_WINDOWS', False)
    monkeypatch.setattr(shell_mod.ShellMixin, 'evaluate_shell_command_safety',
                        lambda self, *a, **k: (True, []))
    monkeypatch.setattr('agent_cascade.utils.tool_path_resolver.resolve_tool_path',
                        lambda *a, **k: '/tmp')
    # Drain-thread join timeout to 0 so the sync path never sleeps.
    monkeypatch.setattr(shell_mod, 'DRAIN_THREAD_JOIN_TIMEOUT', 0)
    monkeypatch.setattr(shell_mod.subprocess, 'Popen', popen_side_effect)
    return om


class TestShellFailureDiagnostic:

    def test_nonzero_exit_still_reports_returncode_and_stderr(self, monkeypatch):
        """Regression guard for the SUCCESS-side path (must NOT be changed): a
        clean non-zero exit reports the return code and the stderr text."""
        om = _make_diag_om(
            monkeypatch,
            lambda *a, **k: _DiagFakeProc(stderr='type: NUL: No such file or directory\n',
                                          returncode=1))
        result = om.execute_shell_command(command='type missing.txt',
                                          justification='inspect', agent_name='agent-1')
        assert 'Command exited with return code 1.' in result, repr(result)
        assert 'No such file or directory' in result, repr(result)

    def test_spawn_failure_reports_type_exit_code_guard_and_budget(self, monkeypatch):
        """Popen itself raises (spawn failure / MemoryError at spawn): the except
        must not collapse to a bare colon — type name, exit-code state, MemoryError
        guard wording, wall-clock budget and the command must all appear."""
        def _boom(*a, **k):
            raise MemoryError  # exception with NO message — the old bare-colon case
        om = _make_diag_om(monkeypatch, _boom)
        result = om.execute_shell_command(command='type huge.bin',
                                          justification='inspect', agent_name='agent-1',
                                          timeout=45)
        assert result.startswith('ERROR: '), repr(result)
        assert 'Approved but execution failed — MemoryError (no message)' in result, repr(result)
        assert 'exit code: unknown (process not spawned)' in result, repr(result)
        assert 'guard: output-size limit' in result, repr(result)
        assert 'wall-clock budget: 45s' in result, repr(result)
        assert "command: 'type huge.bin'" in result, repr(result)

    def test_exception_after_drain_reports_captured_output_and_rc(self, monkeypatch):
        """Fault injected AFTER the pipe drain (the realistic 18-GB-stream shape):
        proc has a real rc and both streams have content; the diagnostic must carry
        the exit code, each stream's first-500-byte head, and the MemoryError guard.
        """
        import agent_cascade.operation_manager.shell as shell_mod

        def _boom_after_drain(text):  # signature of git_autogc_hint_for_output(text)
            raise MemoryError
        monkeypatch.setattr(shell_mod, 'git_autogc_hint_for_output', _boom_after_drain)
        om = _make_diag_om(
            monkeypatch,
            lambda *a, **k: _DiagFakeProc(stdout='A' * 600,
                                          stderr='B' * 600,
                                          returncode=1))
        result = om.execute_shell_command(command='type huge.bin',
                                          justification='inspect', agent_name='agent-1',
                                          timeout=30)
        assert 'Approved but execution failed — MemoryError (no message)' in result, repr(result)
        assert 'exit code: 1' in result, repr(result)
        assert 'stdout (first 500 bytes): ' + repr('A' * 500) in result, repr(result)
        assert 'stderr (first 500 bytes): ' + repr('B' * 500) in result, repr(result)
        assert 'guard: output-size limit' in result, repr(result)
        assert 'wall-clock budget: 30s' in result, repr(result)

    def test_diagnostic_never_rejoins_the_whole_stream(self):
        """The handler runs precisely where an unbounded join may have just failed, so it
        must not attempt one again. Simulate the OOM halfway through materializing the
        stream: a chunk list that raises once more than the head prefix is consumed.
        `''.join(chunks)` hits it (join materializes everything); the bounded head
        collector stops early and still returns a full diagnostic.
        """
        class _OomHalfwayList(list):
            def __iter__(self):
                for i, chunk in enumerate(super().__iter__()):
                    if i == 3:
                        raise MemoryError  # models dying on the multi-GB copy
                    yield chunk

        chunks = _OomHalfwayList(['A' * 200] * 10)
        text = ShellMixin()._shell_failure_diagnostic(
            MemoryError(), None, chunks, [], 30, 'type huge.bin')
        assert 'Approved but execution failed — MemoryError (no message)' in text, repr(text)
        assert 'stdout (first 500 bytes): ' + repr('A' * 500) in text, repr(text)
        assert 'guard: output-size limit' in text, repr(text)
        assert 'wall-clock budget: 30s' in text, repr(text)

    def test_killed_process_reports_unknown_exit_code(self, monkeypatch):
        """Exception raised AFTER the wait but with rc cleared (process killed /
        not finished): the exit-code line must say so instead of lying about a code."""
        def _boom(self, proc, *a, **k):
            proc.returncode = None  # model terminate() having cleared the code
            raise RuntimeError('tree-kill hook exploded')
        monkeypatch.setattr(ShellMixin, '_terminate_shell_process', _boom)
        om = _make_diag_om(
            monkeypatch,
            lambda *a, **k: _DiagFakeProc(stderr='partial\n', returncode=0))
        result = om.execute_shell_command(command='sleep 100',
                                          justification='inspect', agent_name='agent-1')
        assert 'Approved but execution failed — RuntimeError: tree-kill hook exploded' in result, repr(result)
        assert 'exit code: unknown (process killed / not finished)' in result, repr(result)
        assert "stderr (first 500 bytes): 'partial\\n'" in result, repr(result)
        assert 'guard:' not in result, 'non-MemoryError failures must not name the guard'
