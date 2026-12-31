"""BUG_0687: kill-site forensics — [ProcessKill] markers before every kill, and
never-kill (protected-PID) filtering of the previously unfiltered ``/T`` sweeps.

Three families, all mock-only (no real taskkill/wmic/docker/processes):
1. Helpers in agent_cascade.shell_utils: log_process_kill format/attribution,
   get_windows_child_pids parse-vs-failure (None != []), guarded_windows_descendants
   protected-skip + boundary stop + enumeration_ok accounting.
2. Per-site ORDERING tests: the marker call is recorded in the same event list as
   the fake kill primitive, so ``[marker, kill]`` ordering is asserted directly.
3. PIN coverage test: every taskkill / docker kill / os.kill / os.killpg /
   .kill() / .terminate() call site in agent_cascade/ must have marker evidence
   ([ProcessKill] or log_process_kill) within a 15-line lookback window, or an
   explicit (file, line) allowlist entry with a reason.

POSIX arms (killpg) are exercised via create=True patches — safe on any host
because every touched symbol is mocked.
"""

import ast
import glob
import logging
import os
import re
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import agent_cascade.operation_manager.shell as om_shell  # noqa: E402
import agent_cascade.pool.slots as slots_mod  # noqa: E402
import agent_cascade.tools.mcp_manager as mcp_mod  # noqa: E402
import agent_cascade.tools.media_backends.comfyui_server as comfyui_mod  # noqa: E402
import agent_cascade.tools.media_backends.kobold_tts as kobold_mod  # noqa: E402
from agent_cascade.shell_utils import (  # noqa: E402
    guarded_windows_descendants,
    get_windows_child_pids,
    log_process_kill,
)

ME = os.getpid()
ROOT = 100          # tree root being reaped
ANCESTOR = 25988    # a server-like ancestor of ROOT (in the never-kill set)
LEGIT1 = 4444       # real orphaned descendant — must stay killable
LEGIT2 = 5555       # grandchild of LEGIT1 — must stay killable


# ─────────────────────────────────────────────────────────────────────────────
# log_process_kill — the single marker format
# ─────────────────────────────────────────────────────────────────────────────
def _only_marker(caplog):
    lines = [r.getMessage() for r in caplog.records if '[ProcessKill]' in r.getMessage()]
    assert len(lines) == 1
    return lines[0]


class TestLogProcessKill:
    def test_pid_site_format(self, caplog):
        caplog.set_level(logging.DEBUG)
        log_process_kill('comfyui', 4242, action='taskkill /F /T')
        msg = _only_marker(caplog)
        assert 'comfyui' in msg and 'taskkill /F /T' in msg and 'pid=4242' in msg
        # Site, then action, then identifier — the forensic attribution order.
        assert msg.index('comfyui') < msg.index('taskkill /F /T') < msg.index('pid=4242')

    def test_container_site_carries_container_and_kernel(self, caplog):
        caplog.set_level(logging.DEBUG)
        log_process_kill('code-interpreter', container_id='abc123', kernel_id='k7',
                         action='docker kill -s KILL')
        msg = _only_marker(caplog)
        assert 'code-interpreter' in msg and 'docker kill -s KILL' in msg
        assert 'container=abc123' in msg and 'kernel=k7' in msg
        assert msg.index('docker kill -s KILL') < msg.index('container=abc123') < msg.index('kernel=k7')

    def test_empty_action_no_double_space(self, caplog):
        caplog.set_level(logging.DEBUG)
        log_process_kill('x', 7)
        msg = _only_marker(caplog)
        assert 'x' in msg and 'pid=7' in msg
        assert '  ' not in msg

    def test_requires_an_identifier(self):
        """A marker without a numeric PID or container id is not attributable —
        exactly the forensic hole the marker exists to close, so it is a hard error."""
        with pytest.raises(ValueError):
            log_process_kill('x', action='no target')

    def test_pid_must_be_numeric(self):
        with pytest.raises(ValueError):
            log_process_kill('x', 'not-a-pid')


# ─────────────────────────────────────────────────────────────────────────────
# get_windows_child_pids — None (unanswerable) vs [] (clean)
# ─────────────────────────────────────────────────────────────────────────────
class TestGetWindowsChildPids:
    def test_parses_pids_filters_junk(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return MagicMock(returncode=0,
                             stdout='ProcessId\n1000\n2000\njunk\n\n', stderr='')
        monkeypatch.setattr('agent_cascade.shell_utils.subprocess.run', fake_run)
        assert get_windows_child_pids(ROOT) == [1000, 2000]
        assert 'ParentProcessId=100' in calls[0]

    def test_nonzero_returncode_is_none(self, monkeypatch):
        monkeypatch.setattr('agent_cascade.shell_utils.subprocess.run',
                            lambda cmd, **kw: MagicMock(returncode=1, stdout='', stderr=''))
        assert get_windows_child_pids(ROOT) is None

    def test_query_exception_is_none(self, monkeypatch):
        def boom(cmd, **kw):
            raise OSError('wmic missing')
        monkeypatch.setattr('agent_cascade.shell_utils.subprocess.run', boom)
        assert get_windows_child_pids(ROOT) is None


# ─────────────────────────────────────────────────────────────────────────────
# guarded_windows_descendants — protected skip + boundary + enumeration_ok
# ─────────────────────────────────────────────────────────────────────────────
class TestGuardedWindowsDescendants:
    def _ppid_map(self):
        # ME is an ancestor of ROOT, so ME lands in the never-kill set.
        return {ROOT: ME, ME: 4, 4: 0}.get

    def test_protected_child_skipped_and_logged_boundary_stops_walk(self, caplog):
        caplog.set_level(logging.DEBUG)
        queried = []

        def children(pid):
            queried.append(pid)
            return {ROOT: [LEGIT1, ME], ME: [8888], LEGIT1: [LEGIT2]}.get(pid, [])

        killable, skipped, ok = guarded_windows_descendants(
            ROOT, 'unit', get_parent_pid=self._ppid_map(), child_func=children)
        assert killable == [LEGIT1, LEGIT2]           # BFS order (reversed = leaves first)
        assert skipped == [ME]
        assert ok is True
        assert ME not in queried                       # never queried the protected subtree
        skip_lines = [r.getMessage() for r in caplog.records
                      if 'skipping protected PID' in r.getMessage()]
        assert len(skip_lines) == 1 and f'PID {ME}' in skip_lines[0] and str(ROOT) in skip_lines[0]

    def test_query_failure_flags_enumeration_incomplete(self):
        def children(pid):
            return [LEGIT1] if pid == ROOT else None
        killable, skipped, ok = guarded_windows_descendants(
            ROOT, 'unit', get_parent_pid=self._ppid_map(), child_func=children)
        assert killable == [LEGIT1]
        assert skipped == []
        assert ok is False

    def test_cycle_and_depth_are_bounded(self):
        def children(pid):
            return [ROOT] if pid == LEGIT1 else [LEGIT1]
        killable, skipped, ok = guarded_windows_descendants(
            ROOT, 'unit', get_parent_pid=self._ppid_map(), child_func=children, max_depth=3)
        assert killable == [LEGIT1]                    # no revisit, no infinite loop

    def test_empty_closure_is_clean(self):
        killable, skipped, ok = guarded_windows_descendants(
            ROOT, 'unit', get_parent_pid=self._ppid_map(), child_func=lambda pid: [])
        assert (killable, skipped, ok) == ([], [], True)


# ─────────────────────────────────────────────────────────────────────────────
# Site ordering: comfyui — taskkill /F /T (nt) and os.kill SIGKILL (posix)
# ─────────────────────────────────────────────────────────────────────────────
class TestComfyuiMarkers:
    def test_nt_taskkill_marked_before_kill(self, monkeypatch):
        events = []
        monkeypatch.setattr(comfyui_mod.os, 'name', 'nt')
        monkeypatch.setattr(comfyui_mod, 'log_process_kill',
                            lambda site, pid=None, **kw: events.append(
                                ('marker', site, pid, kw.get('action'))))

        def fake_run(cmd, **kw):
            events.append(('taskkill', cmd))
            return MagicMock(returncode=0)
        monkeypatch.setattr(comfyui_mod, 'subprocess',
                            types.SimpleNamespace(run=fake_run, DEVNULL=0))
        comfyui_mod._kill_process_tree(4242)
        assert events == [('marker', 'comfyui', 4242, 'taskkill /F /T'),
                          ('taskkill', ['taskkill', '/F', '/T', '/PID', '4242'])]

    def test_posix_os_kill_marked_before_kill(self, monkeypatch):
        events = []
        monkeypatch.setattr(comfyui_mod.os, 'name', 'posix')
        monkeypatch.setattr(comfyui_mod.os, 'kill', lambda pid, sig: events.append(('os_kill', pid, sig)))
        monkeypatch.setattr(comfyui_mod, 'log_process_kill',
                            lambda site, pid=None, **kw: events.append(
                                ('marker', site, pid, kw.get('action'))))
        comfyui_mod._kill_process_tree(4242)
        assert events == [('marker', 'comfyui', 4242, 'os.kill SIGKILL'),
                          ('os_kill', 4242, 9)]


# ─────────────────────────────────────────────────────────────────────────────
# Site ordering + protection: kobold tree kill
# ─────────────────────────────────────────────────────────────────────────────
def _install_kobold_fakes(monkeypatch, events, guarded_result):
    monkeypatch.setattr(kobold_mod, 'guarded_windows_descendants',
                        lambda pid, site: guarded_result)
    monkeypatch.setattr(kobold_mod, 'log_process_kill',
                        lambda site, pid=None, **kw: events.append(
                            ('marker', site, pid, kw.get('action'))))

    def fake_run(cmd, **kw):
        events.append(('taskkill', cmd))
        return MagicMock(returncode=0)
    monkeypatch.setattr(kobold_mod, 'subprocess',
                        types.SimpleNamespace(run=fake_run, DEVNULL=0,
                                              TimeoutExpired=__import__('subprocess').TimeoutExpired))


class TestKoboldTreeKill:
    def test_clean_closure_single_T_sweep_marked(self, monkeypatch):
        events = []
        _install_kobold_fakes(monkeypatch, events, ([LEGIT1, LEGIT2], [], True))
        kobold_mod._kill_process_tree(ROOT)
        assert events[0] == ('marker', 'kobold-tts', ROOT, 'taskkill /T /F + 2 descendant(s)')
        tsk = [e for e in events if e[0] == 'taskkill']
        assert len(tsk) == 1 and tsk[0][1] == ['taskkill', '/T', '/F', '/PID', str(ROOT)]

    def test_protected_hit_switches_to_leaf_by_leaf_F_no_T(self, monkeypatch):
        events = []
        _install_kobold_fakes(monkeypatch, events, ([LEGIT1, LEGIT2], [ANCESTOR], True))
        kobold_mod._kill_process_tree(ROOT)
        tsk = [e[1] for e in events if e[0] == 'taskkill']
        # Leaves first (reversed BFS), root last; /T never appears in guarded mode.
        assert tsk == [['taskkill', '/F', '/PID', str(LEGIT2)],
                       ['taskkill', '/F', '/PID', str(LEGIT1)],
                       ['taskkill', '/F', '/PID', str(ROOT)]]
        for cmd in tsk:
            assert '/T' not in cmd
        markers = [e for e in events if e[0] == 'marker']
        assert len(markers) == 3
        # Interleaving: every kill call is preceded by its marker.
        seq = [e[0] for e in events]
        assert seq == ['marker', 'taskkill', 'marker', 'taskkill', 'marker', 'taskkill']
        assert markers[-1][1] == 'kobold-tts' and markers[-1][2] == ROOT
        assert 'guarded' in markers[-1][3] and 'no /T' in markers[-1][3]

    def test_non_enumerable_keeps_T_sweep(self, monkeypatch):
        """Documented policy: an unanswerable query fabricates no staleness — /T
        still runs (the kernel walks the live tree) so the GPU child is never orphaned."""
        events = []
        _install_kobold_fakes(monkeypatch, events, ([], [], False))
        kobold_mod._kill_process_tree(ROOT)
        tsk = [e[1] for e in events if e[0] == 'taskkill']
        assert tsk == [['taskkill', '/T', '/F', '/PID', str(ROOT)]]
        assert events[0] == ('marker', 'kobold-tts', ROOT, 'taskkill /T /F')


# ─────────────────────────────────────────────────────────────────────────────
# Site ordering + protection: pool/slots degrade fallback
# ─────────────────────────────────────────────────────────────────────────────
class TestSlotsFallbackKill:
    def drive_fallback(self, monkeypatch, events, proc):
        """Drive the degrade fallback through its public entry point:
        ``kill_foreground_process_trees`` with no OperationManager helper
        degrades to the per-handle fallback; the returned count is the
        observable, kill/marker events land in the boundary mocks."""
        monkeypatch.setattr(slots_mod, 'log_process_kill',
                            lambda site, pid=None, **kw: events.append(
                                ('marker', site, pid, kw.get('action'))))
        pool = types.SimpleNamespace(
            operation_manager=None,
            _foreground_lock=threading.Lock(),
            _foreground_processes={'inst': {proc}},
        )
        return slots_mod.SlotsMixin.kill_foreground_process_trees(pool, 'inst')

    def test_nt_clean_uses_tree_taskkill_floor_marked_before_kill(self, monkeypatch):
        events = []
        monkeypatch.setattr(slots_mod.os, 'name', 'nt')
        monkeypatch.setattr(slots_mod, 'guarded_windows_descendants',
                            lambda pid, site: ([], [], True))
        monkeypatch.setattr(om_shell, '_run_taskkill',
                            lambda pid, timeout=10, tree=False: events.append(
                                ('taskkill', pid, tree)))
        proc = MagicMock()
        proc.pid = ROOT
        assert self.drive_fallback(monkeypatch, events, proc) == 1
        assert events == [('taskkill', ROOT, True),
                          ('marker', 'slots-fallback', ROOT, 'proc.kill()')]
        proc.kill.assert_called_once_with()

    def test_nt_protected_reaps_leaves_without_tree_flag(self, monkeypatch):
        events = []
        monkeypatch.setattr(slots_mod.os, 'name', 'nt')
        monkeypatch.setattr(slots_mod, 'guarded_windows_descendants',
                            lambda pid, site: ([LEGIT1, LEGIT2], [ANCESTOR], True))
        monkeypatch.setattr(om_shell, '_run_taskkill',
                            lambda pid, timeout=10, tree=False: events.append(
                                ('taskkill', pid, tree)))
        proc = MagicMock()
        proc.pid = ROOT
        assert self.drive_fallback(monkeypatch, events, proc) == 1
        # No /T anywhere: guarded mode calls _run_taskkill without tree=True.
        assert events == [('taskkill', LEGIT2, False), ('taskkill', LEGIT1, False),
                          ('taskkill', ROOT, False),
                          ('marker', 'slots-fallback', ROOT, 'proc.kill()')]
        proc.kill.assert_called_once_with()

    def test_posix_killpg_marked_before_kill(self, monkeypatch):
        events = []
        monkeypatch.setattr(slots_mod.os, 'name', 'posix')
        monkeypatch.setattr(slots_mod.os, 'getpgid', lambda pid: 7, raising=False)
        monkeypatch.setattr(slots_mod.os, 'killpg',
                            lambda pgid, sig: events.append(('killpg', pgid, sig)), raising=False)
        monkeypatch.setattr(slots_mod.signal, 'SIGKILL', 9, raising=False)  # absent on Windows hosts
        proc = MagicMock()
        proc.pid = ROOT
        assert self.drive_fallback(monkeypatch, events, proc) == 1
        import signal as sig_mod
        assert events == [('marker', 'slots-fallback', ROOT, 'killpg SIGKILL'),
                          ('killpg', 7, sig_mod.SIGKILL),
                          ('marker', 'slots-fallback', ROOT, 'proc.kill()')]

    def test_missing_pid_still_kills_floor_without_marker(self, monkeypatch):
        """proc.kill() floor must run even without an attributable pid; no marker
        rather than raising (the marker helper forbids identifier-less marks)."""
        events = []
        proc = MagicMock()
        proc.pid = None
        assert self.drive_fallback(monkeypatch, events, proc) == 1
        proc.kill.assert_called_once_with()
        assert events == []


# ─────────────────────────────────────────────────────────────────────────────
# exec_start omission pin: foreground handles have no launch baseline
# ─────────────────────────────────────────────────────────────────────────────
def test_foreground_terminate_called_without_exec_start():
    """Deliberate omission (documented in kill_foreground_process_trees): the
    foreground registry stores only (instance, proc) — no exec_start baseline —
    so the shared tree-killer runs ungated for AC-owned foreground handles. If
    registration ever stores a baseline, this test must change with it."""
    calls = []

    class FakeOM:
        def _terminate_shell_process(self, proc, *args, **kwargs):
            calls.append((proc, args, kwargs))

    pool = types.SimpleNamespace(
        operation_manager=FakeOM(),
        _foreground_lock=threading.Lock(),
        _foreground_processes={'inst': {object()}},
    )
    killed = slots_mod.SlotsMixin.kill_foreground_process_trees(pool, 'inst')
    assert killed == 1
    assert len(calls) == 1
    proc, args, kwargs = calls[0]
    assert args == () and kwargs == {}   # exactly one positional, no exec_start


# ─────────────────────────────────────────────────────────────────────────────
# Site: MCP shutdown — marker before terminate, bounded hard-kill fallback
# ─────────────────────────────────────────────────────────────────────────────
class _FakeMCPProc:
    def __init__(self, pid, alive, events):
        self.pid = pid
        self.alive = alive          # returncode stays None → terminate ignored
        self.events = events

    @property
    def returncode(self):
        return None if self.alive else 0

    def terminate(self):
        self.events.append('terminate')

    def kill(self):
        self.events.append('kill')
        self.alive = False


def _make_mcp_manager(processes):
    mgr = object.__new__(mcp_mod.MCPManager)
    mgr.clients = {}
    mgr._mcp_lock = threading.Lock()
    for name in ('_connected_servers', '_server_tools', '_parked_servers',
                 '_connecting', '_tool_server_map', '_suppressed', '_config_disabled'):
        setattr(mgr, name, {})
    mgr.processes = processes
    mgr.loop = MagicMock()
    mgr.loop_thread = MagicMock()
    return mgr


def _install_mcp_fakes(monkeypatch, events, all_tasks):
    monkeypatch.setattr(mcp_mod, 'log_process_kill',
                        lambda site, pid=None, **kw: events.append(
                            ('marker', site, pid, kw.get('action'))))
    monkeypatch.setattr(mcp_mod.time, 'sleep', lambda s: None)
    monkeypatch.setattr(mcp_mod, 'MCP_HARD_KILL_GRACE_S', 0.05)
    monkeypatch.setattr(mcp_mod.asyncio, 'all_tasks', all_tasks)


class TestMCPShutdownFallback:
    def test_hung_child_hard_killed_after_terminate_marker(self, monkeypatch):
        events = []
        proc = _FakeMCPProc(111, alive=True, events=events)
        _install_mcp_fakes(monkeypatch, events, lambda loop: [1])
        _make_mcp_manager([proc]).shutdown()
        assert events == [('marker', 'mcp', 111, 'terminate()'), 'terminate',
                          ('marker', 'mcp', 111, 'kill() (terminate ignored)'), 'kill']

    def test_exited_child_not_hard_killed(self, monkeypatch):
        events = []
        proc = _FakeMCPProc(222, alive=False, events=events)
        _install_mcp_fakes(monkeypatch, events, lambda loop: [1])
        _make_mcp_manager([proc]).shutdown()
        assert events == [('marker', 'mcp', 222, 'terminate()'), 'terminate']

    def test_graceful_path_issues_no_fallback_kills(self, monkeypatch):
        events = []
        proc = _FakeMCPProc(333, alive=True, events=events)
        _install_mcp_fakes(monkeypatch, events, lambda loop: [])
        _make_mcp_manager([proc]).shutdown()
        assert events == []
        assert proc.events == []


# ─────────────────────────────────────────────────────────────────────────────
# PIN coverage: every kill primitive in agent_cascade/ is marked or allowlisted
# ─────────────────────────────────────────────────────────────────────────────
_PKG_DIR = Path(__file__).resolve().parents[1] / 'agent_cascade'

# (relative path, line) -> reason, keyed by exact line so a new kill site added
# to the same file is never silently excused. Only legitimate exclusions:
# - SIGINT killpg sites are graceful interrupts (auto-detected: SIGINT arg)
# - pool/lifecycle inst.terminate() is an instance-lifecycle state transition
#   that DELEGATES the OS kill to the marked tracker chokepoints.
# - GenerateConsoleCtrlEvent is a graceful Ctrl+C interrupt, not a hard kill.
_KILL_ALLOWLIST = {
    ('pool/lifecycle.py', 438): 'AgentInstance.terminate(): logical lifecycle transition; OS kills happen in the marked tracker chokepoints (delegation caller)',
    ('pool/lifecycle.py', 590): 'AgentInstance.terminate(): logical lifecycle transition; OS kills happen in the marked tracker chokepoints (delegation caller)',
}

def _allowlisted(relpath: str, lineno: int) -> bool:
    return (relpath.replace('\\', '/'), lineno) in _KILL_ALLOWLIST


def _is_signal_zero(node) -> bool:
    """True when the signal argument is the literal 0 (liveness probe)."""
    args = list(node.args) + [kw.value for kw in node.keywords if kw.arg in ('sig', 'signal')]
    return any(isinstance(a, ast.Constant) and a.value == 0
               and not isinstance(a.value, bool) for a in args[1:])

def _subprocess_aliases(tree):
    """Map local names to subprocess entry points.

    Returns {name: 'run'|'Popen'|'subprocess'} where 'subprocess' marks a
    module alias (``import subprocess as sp``) whose attributes are checked.
    """
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == 'subprocess':
            for alias in node.names:
                if alias.name in ('run', 'Popen'):
                    aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'subprocess':
                    aliases[alias.asname or 'subprocess'] = 'subprocess'
    return aliases

def _is_kill_argv(vals) -> bool:
    if not vals:
        return False
    el0 = vals[0]
    return (el0 in ('taskkill', 'pkill', 'killall')
            or (el0 == 'docker' and 'kill' in vals)
            or any('Stop-Process' in v or 'Kill-Process' in v for v in vals))

def _classify_kill_sites(tree, lines):
    """Yield (lineno, kind) for every kill primitive, auto-skipping SIGINT
    sends and signal-0 liveness probes."""
    aliases = _subprocess_aliases(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        # os.kill / os.killpg (attribute chain ending in kill/killpg on 'os')
        if isinstance(f, ast.Attribute) and f.attr in ('kill', 'killpg') \
                and isinstance(f.value, ast.Name) and f.value.id == 'os':
            # SIGINT arg: graceful interrupt, not a kill (e.g. tracker send_ctrl_c).
            arg_srcs = [ast.unparse(a) for a in node.args]
            if any('SIGINT' in s for s in arg_srcs) or _is_signal_zero(node):
                continue
            yield node.lineno, 'os.' + f.attr
            continue
        # Native hard kill (ctypes). GenerateConsoleCtrlEvent is a graceful
        # Ctrl+C interrupt, not a hard kill, and is exempt by design.
        if isinstance(f, ast.Attribute) and f.attr == 'TerminateProcess':
            yield node.lineno, f.attr
            continue
        # subprocess.run/Popen, incl. `from subprocess import Popen` aliases
        # and `import subprocess as sp` module aliases.
        entry = None
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                and aliases.get(f.value.id) == 'subprocess' and f.attr in ('run', 'Popen'):
            entry = f.attr
        elif isinstance(f, ast.Name) and aliases.get(f.id) in ('run', 'Popen'):
            entry = aliases[f.id]
        if entry is not None and node.args:
            first = node.args[0]
            if isinstance(first, (ast.List, ast.Tuple)):
                vals = [e.value for e in first.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if _is_kill_argv(vals):
                    yield node.lineno, 'subprocess.' + entry
            continue
        # Handle .kill() / .terminate(), with or without arguments.
        if isinstance(f, ast.Attribute) and f.attr in ('kill', 'terminate'):
            yield node.lineno, f.attr

def _own_body_nodes(root):
    """AST nodes in root's own body, excluding nested function/class bodies."""
    stack = list(getattr(root, 'body', []))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not root:
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))

def _is_marker_call(node) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if (isinstance(f, ast.Name) and f.id == 'log_process_kill') or \
            (isinstance(f, ast.Attribute) and f.attr == 'log_process_kill'):
        return True
    # unparse covers f-string markers (logger.debug(f"[ProcessKill] ...")) as
    # well as plain string constants.
    return any('[ProcessKill]' in ast.unparse(a)
               for a in list(node.args) + [kw.value for kw in node.keywords])

def _enclosing_function(tree, lineno):
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.lineno <= lineno <= (node.end_lineno or node.lineno):
            if best is None or node.lineno > best.lineno:
                best = node
    return best

def _marker_before(tree, lineno) -> bool:
    """A marker call strictly before lineno, in the same function body only."""
    root = _enclosing_function(tree, lineno) or tree
    return any(isinstance(n, ast.Call) and n.lineno < lineno and _is_marker_call(n)
               for n in _own_body_nodes(root))

def _marker_in_function(tree, lineno) -> bool:
    """A marker call anywhere in the same function body (assembly sweep).

    The choke-point helpers assemble argv before emitting the marker, which
    still precedes the dispatch, so assembly only needs same-function
    evidence, unlike a kill primitive which needs a preceding marker.
    """
    root = _enclosing_function(tree, lineno) or tree
    return any(isinstance(n, ast.Call) and _is_marker_call(n)
               for n in _own_body_nodes(root))


def test_every_kill_site_has_marker_evidence():
    sites = {}
    for path in sorted(glob.glob(str(_PKG_DIR / '**' / '*.py'), recursive=True)):
        rel = os.path.relpath(path, _PKG_DIR)
        src = Path(path).read_text(encoding='utf-8')
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            raise AssertionError(f'PIN test cannot parse {rel}: {e}')
        for lineno, kind in _classify_kill_sites(tree, src.splitlines()):
            if _allowlisted(rel, lineno) or _marker_before(tree, lineno):
                continue
            sites.setdefault(rel, []).append((lineno, kind))
    if sites:
        detail = '; '.join(f'{f}:{[f"{l}:{k}" for l, k in v]}' for f, v in sorted(sites.items()))
        pytest.fail('kill-site PIN: unmarked kill sites - add log_process_kill '
                    f'before the kill (or an allowlisted reason): {detail}')


def test_allowlist_entries_match_classified_sites():
    """No dead allowlist entries: every (file, line) must be a real site."""
    for (rel, lineno), reason in sorted(_KILL_ALLOWLIST.items()):
        path = _PKG_DIR / rel.replace('/', os.sep)
        tree = ast.parse(path.read_text(encoding='utf-8'))
        assert any(l == lineno for l, _ in _classify_kill_sites(tree, [])), \
            f'allowlist entry {rel}:{lineno} ({reason}) matches no classified kill site'


# Assembly sweep supplement: the AST classifier only sees kill argv built with
# a literal list dispatched to subprocess directly, so a parameterized helper
# (e.g. kobold's _taskkill(args)) hides its call sites from the AST PIN. This
# sweep catches any line that *assembles* a kill argv (`['taskkill'...`,
# `['pkill'...`, or a Stop-Process string) regardless of how it is dispatched,
# requiring a marker call before it in the same function body.
_KILL_ARGV_RE = re.compile(r"\[\s*['\"](?:taskkill|pkill|killall)|Stop-Process", re.IGNORECASE)


def test_every_kill_argv_assembly_has_marker_evidence():
    offenders = {}
    for path in sorted(glob.glob(str(_PKG_DIR / '**' / '*.py'), recursive=True)):
        rel = os.path.relpath(path, _PKG_DIR)
        src = Path(path).read_text(encoding='utf-8')
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            raise AssertionError(f'PIN test cannot parse {rel}: {e}')
        for i, line in enumerate(src.splitlines()):
            if _KILL_ARGV_RE.search(line) and not _marker_in_function(tree, i + 1):
                offenders.setdefault(rel, []).append((i + 1, line.strip()))
    if offenders:
        detail = '; '.join(f'{f}:{[f"{l} ({s})" for l, s in v]}' for f, v in sorted(offenders.items()))
        pytest.fail('kill-site PIN supplement: kill argv assembled without a '
                    f'marker call before it in the same function: {detail}')


class TestKillClassifierSynthetic:
    """Non-vacuity: each primitive class is flagged, probes are exempt."""

    @staticmethod
    def _sites(src):
        return list(_classify_kill_sites(ast.parse(src), src.splitlines()))

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_signal_zero_probe_exempt(self):
        assert self._sites('import os\ndef f(pid):\n    os.kill(pid, 0)\n') == []
        assert self._sites('import os\ndef f(pid):\n    os.killpg(pid, 0)\n') == []

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_real_kill_still_flagged(self):
        assert self._sites('import os\ndef f(pid):\n    os.kill(pid, 9)\n') == [(3, 'os.kill')]

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_popen_import_alias_flagged(self):
        src = "from subprocess import Popen\ndef f():\n    Popen(['taskkill', '/F'])\n"
        assert self._sites(src) == [(3, 'subprocess.Popen')]
        src = "from subprocess import Popen as PP\ndef f():\n    PP(['pkill', 'x'])\n"
        assert self._sites(src) == [(3, 'subprocess.Popen')]

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_module_alias_flagged(self):
        src = "import subprocess as sp\ndef f():\n    sp.run(['pkill', '-9', 'x'])\n"
        assert self._sites(src) == [(3, 'subprocess.run')]

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_pkill_and_stop_process_flagged(self):
        assert self._sites("import subprocess\ndef f():\n    subprocess.run(['pkill', '-9', 'x'])\n") == [(3, 'subprocess.run')]
        src = "import subprocess\ndef f():\n    subprocess.run(['powershell', '-Command', 'Stop-Process -Id 1'])\n"
        assert self._sites(src) == [(3, 'subprocess.run')]

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_terminate_process_flagged(self):
        src = 'def f(h):\n    kernel.TerminateProcess(h, 1)\n'
        assert self._sites(src) == [(2, 'TerminateProcess')]

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_kill_with_argument_flagged(self):
        assert self._sites('def f(p):\n    p.kill(9)\n') == [(2, 'kill')]

    @pytest.mark.blackbox_exempt('JWB: test-only AST kill classifier, no production public API; synthetic source input -> classified (lineno, kind) output is its only observable')
    def test_marker_in_nested_function_does_not_count(self):
        src = ('def outer(p):\n    def inner():\n        log_process_kill("x", p)\n'
               '    p.kill()\n')
        tree = ast.parse(src)
        assert not _marker_before(tree, 4)
        src2 = 'def outer(p):\n    log_process_kill("x", p)\n    p.kill()\n'
        assert _marker_before(ast.parse(src2), 3)
