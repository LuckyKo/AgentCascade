"""Kill-site coverage: every kill primitive is marked, every ``/T`` is gated.

AST-based invariant over the whole package (``agent_cascade/**/*.py``,
``tools/**/*.py``, ``scripts/**/*.py``), discovered by glob, plus a textual
audit of every ``.bat``/``.ps1``/``.sh`` file. For each enclosing function:

* every kill primitive (``taskkill`` / ``pkill`` / PowerShell
  ``Stop-Process`` / ``docker kill`` subprocess call, ``.kill()`` /
  ``.terminate()``, ``os.kill`` / ``os.killpg``, ctypes
  ``TerminateProcess``, and calls into allowlisted kill helpers with a
  literal kill argv) must be preceded in the same function body by a
  ``log_process_kill`` call or a ``[ProcessKill]`` log call - except calls
  into the ``_run_taskkill`` chokepoint, which emits its own marker, and
  the graceful SIGINT ``killpg`` interrupt and signal-0 liveness probes;
* every tree kill (``taskkill ... /T`` argv, or ``_run_taskkill(...,
  tree=True)``) must be preceded in the same function body by a
  protected-closure check (``build_protected_kill_pids`` /
  ``guarded_windows_descendants`` / ``_tree_flag_safe`` /
  ``_ppid_closure_contains_any`` / ``tree_flag_safe``), because ``/T``
  resolves the tree inside taskkill with no exclusion support.

Marker/gate evidence is an AST call in the same function body (nested
function bodies do not count), never a text window. Dev-only scripts that
kill only handles they spawned are on a reason-coded allowlist.

The watchdog batch file is checked textually: its single-PID kill must be
preceded by a ``[ProcessKill]`` echo, must not use ``/T``, and must be
gated against killing the watchdog itself or an ancestor PID.

Matching is on function names / string literals, never line numbers, so
refactors that keep the invariants green stay green. Removing a marker or
a gate from any site turns this test red.
"""

import ast
import glob
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GATE_TOKENS = (
    'build_protected_kill_pids',
    'guarded_windows_descendants',
    '_tree_flag_safe',
    '_ppid_closure_contains_any',
    'tree_flag_safe',
    '_tree_kill_is_safe',
)

MARKER = '[ProcessKill]'

# Dev-only files that kill only handles they spawned themselves. Reason-coded
# per file; a production file must never be added here.
DEV_SCRIPT_ALLOWLIST = {
    'tools/spawn_matrix.py': 'dev A/B driver: kills only Popen handles it spawned in the same run',
    'benchmark/deepplanning/travelplanning/run.sh': 'dev benchmark trap: pkill -P $$ kills only own-shell children',
    'start_watchdog.bat': 'watchdog port-owner kill: covered by test_watchdog_kill_is_marked_and_single_pid',
}

# (file, lineno) -> reason: primitives exempted at exactly one site, e.g.
# instance-lifecycle transitions that delegate the OS kill to marked
# chokepoints. Keyed by line so a new site in the same file is flagged.
PRIMITIVE_ALLOWLIST = {
    ('agent_cascade/pool/lifecycle.py', 438): 'AgentInstance.terminate(): lifecycle transition delegating OS kills to marked tracker chokepoints',
    ('agent_cascade/pool/lifecycle.py', 590): 'AgentInstance.terminate(): lifecycle transition delegating OS kills to marked tracker chokepoints',
}

# Helper functions that dispatch a caller-supplied argv to subprocess. A
# call into one with a literal kill argv is audited at the call site, in
# the enclosing function (the helper itself takes the argv as a parameter,
# so the marker/gate must precede the call, not live inside the helper).
KILL_HELPERS = {
    'agent_cascade/tools/media_backends/kobold_tts.py': {
        '_taskkill': 'dispatches caller-supplied taskkill argv; call sites audited',
    },
}


def _norm(path):
    return path.replace('\\', '/')


def _discover_py_files():
    """All Python files in scope, globbed like the marker pin."""
    files = []
    for base in ('agent_cascade', 'tools', 'scripts'):
        files.extend(glob.glob(os.path.join(ROOT, base, '**', '*.py'), recursive=True))
    return sorted(_norm(os.path.relpath(p, ROOT)) for p in files)


def _lines(path):
    with open(path, encoding='utf-8', errors='replace') as fh:
        return fh.read().splitlines()


def _argv_literals(node):
    """String literals of a List/Tuple argv node, else []."""
    if isinstance(node, (ast.List, ast.Tuple)):
        return [elt.value for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
    return []


def _assigned_argv(func, name):
    """Literals from ``name = [...]`` (incl. both ``IfExp`` branches) in ``func``."""
    found = []
    for sub in ast.walk(func):
        if not (isinstance(sub, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in sub.targets)):
            continue
        stack = [sub.value]
        while stack:
            value = stack.pop()
            if isinstance(value, (ast.List, ast.Tuple)):
                found.extend(_argv_literals(value))
            elif isinstance(value, ast.IfExp):
                stack.extend([value.body, value.orelse])
    return found


def _subprocess_aliases(tree):
    """Map local names to subprocess entry points ('run'/'Popen'/'subprocess')."""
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


def _is_subprocess_call(node, aliases):
    """Return 'run'/'Popen' if node is a subprocess dispatch, else None."""
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
            and aliases.get(f.value.id) == 'subprocess' and f.attr in ('run', 'Popen'):
        return f.attr
    if isinstance(f, ast.Name) and aliases.get(f.id) in ('run', 'Popen'):
        return aliases[f.id]
    return None


def _is_signal_zero(node):
    """True when the signal argument is the literal 0 (liveness probe)."""
    args = list(node.args) + [kw.value for kw in node.keywords if kw.arg in ('sig', 'signal')]
    return any(isinstance(a, ast.Constant) and a.value == 0
               and not isinstance(a.value, bool) for a in args[1:])


def _is_kill_argv(argv):
    return bool(argv) and (
        argv[0] in ('taskkill', 'pkill', 'killall')
        or (argv[0] == 'docker' and 'kill' in argv)
        or any('Stop-Process' in v or 'Kill-Process' in v for v in argv))


def _own_nodes(func):
    """AST nodes in func's own body, excluding nested function/class bodies."""
    stack = list(func.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not func:
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_marker_call(node):
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if (isinstance(f, ast.Name) and f.id == 'log_process_kill') or \
            (isinstance(f, ast.Attribute) and f.attr == 'log_process_kill'):
        return True
    return any(MARKER in ast.unparse(a)
               for a in list(node.args) + [kw.value for kw in node.keywords])


def _marker_before(func, lineno):
    return any(isinstance(n, ast.Call) and n.lineno < lineno and _is_marker_call(n)
               for n in _own_nodes(func))


def _has_gate_before(func, lineno):
    for node in _own_nodes(func):
        if getattr(node, 'lineno', 0) >= lineno:
            continue
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id in GATE_TOKENS) or \
                    (isinstance(f, ast.Attribute) and f.attr in GATE_TOKENS):
                return True
        elif isinstance(node, ast.Name) and node.id in GATE_TOKENS:
            return True
    return False


def _check_function(path, lines, func, aliases=None):
    """Return (violations, tree_site_count, primitive_count) for one function."""
    aliases = aliases or {}
    rel = _norm(path)
    violations, tree_sites, primitives = [], 0, 0

    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue

        # Chokepoint call: marker is emitted inside _run_taskkill itself.
        if isinstance(node.func, ast.Name) and node.func.id == '_run_taskkill':
            tree_kw = next((kw for kw in node.keywords if kw.arg == 'tree'), None)
            if tree_kw is not None and isinstance(tree_kw.value, ast.Constant) \
                    and tree_kw.value.value is True:
                tree_sites += 1
                if not _has_gate_before(func, node.lineno):
                    violations.append(
                        f'{path}:{node.lineno} _run_taskkill(tree=True) in '
                        f'{func.name} with no preceding protected-closure gate')
            continue

        # Helper-routed argv: a literal kill argv passed to an allowlisted
        # kill helper is audited at this call site, in the enclosing function.
        helpers = KILL_HELPERS.get(rel, {})
        if isinstance(node.func, ast.Name) and node.func.id in helpers and node.args:
            argv = _argv_literals(node.args[0])
            if _is_kill_argv(argv):
                primitives += 1
                if not _marker_before(func, node.lineno):
                    violations.append(
                        f'{path}:{node.lineno} {node.func.id} kill argv in '
                        f'{func.name} with no preceding [ProcessKill] marker')
                if argv[0] == 'taskkill' and '/T' in argv:
                    tree_sites += 1
                    if not _has_gate_before(func, node.lineno):
                        violations.append(
                            f'{path}:{node.lineno} {node.func.id} taskkill /T in '
                            f'{func.name} with no preceding protected-closure gate')
            continue

        # subprocess taskkill / pkill / Stop-Process / docker kill
        # (literal argv or assigned variable, incl. import aliases).
        entry = _is_subprocess_call(node, aliases)
        if entry is not None and node.args:
            argv = _argv_literals(node.args[0])
            if not argv and isinstance(node.args[0], ast.Name):
                argv = _assigned_argv(func, node.args[0].id)
            if _is_kill_argv(argv):
                primitives += 1
                if not _marker_before(func, node.lineno):
                    violations.append(
                        f'{path}:{node.lineno} kill argv ({argv[0]}) '
                        f'in {func.name} with no preceding [ProcessKill] marker')
                if argv[0] == 'taskkill' and '/T' in argv:
                    tree_sites += 1
                    if not _has_gate_before(func, node.lineno):
                        violations.append(
                            f'{path}:{node.lineno} taskkill /T in {func.name} '
                            f'with no preceding protected-closure gate')
            continue

        # os.kill / os.killpg (graceful SIGINT interrupt and signal-0
        # liveness probes are exempt).
        if (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'os' and node.func.attr in ('kill', 'killpg')):
            if node.func.attr == 'killpg' and any('SIGINT' in ast.dump(a) for a in node.args):
                continue
            if _is_signal_zero(node):
                continue
            primitives += 1
            if not _marker_before(func, node.lineno):
                violations.append(
                    f'{path}:{node.lineno} os.{node.func.attr} in {func.name} '
                    f'with no preceding [ProcessKill] marker')
            continue

        # ctypes native hard kill.
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'TerminateProcess':
            primitives += 1
            if not _marker_before(func, node.lineno):
                violations.append(
                    f'{path}:{node.lineno} TerminateProcess in {func.name} '
                    f'with no preceding [ProcessKill] marker')
            continue

        # Handle-only .kill() / .terminate() on a Popen-like object.
        if isinstance(node.func, ast.Attribute) and node.func.attr in ('kill', 'terminate'):
            if (rel, node.lineno) in PRIMITIVE_ALLOWLIST:
                continue
            primitives += 1
            if not _marker_before(func, node.lineno):
                violations.append(
                    f'{path}:{node.lineno} .{node.func.attr}() in {func.name} '
                    f'with no preceding [ProcessKill] marker')

    return violations, tree_sites, primitives


def _audit():
    violations, tree_sites, primitives = [], 0, 0
    for rel in _discover_py_files():
        if rel in DEV_SCRIPT_ALLOWLIST:
            continue
        path = os.path.join(ROOT, *rel.split('/'))
        lines = _lines(path)
        tree = ast.parse('\n'.join(lines), filename=rel)
        aliases = _subprocess_aliases(tree)
        for func in ast.walk(tree):
            if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                v, t, p = _check_function(rel, lines, func, aliases)
                violations.extend(v)
                tree_sites += t
                primitives += p
    return violations, tree_sites, primitives


def _audit_shell_scripts():
    """Kill lines in .bat/.ps1/.sh files, excluding reason-coded dev files."""
    offenders = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames
                       if d not in ('.git', '__pycache__', 'node_modules', '.venv', 'venv', 'build', 'dist')]
        for name in filenames:
            if not name.lower().endswith(('.bat', '.ps1', '.sh')):
                continue
            rel = _norm(os.path.relpath(os.path.join(dirpath, name), ROOT))
            if rel in DEV_SCRIPT_ALLOWLIST:
                continue
            for i, ln in enumerate(_lines(os.path.join(dirpath, name))):
                low = ln.lower()
                if 'taskkill' in low or 'pkill' in low or 'stop-process' in low \
                        or 'kill -' in low and 'kill -0' not in low:
                    offenders.append(f'{rel}:{i + 1} {ln.strip()}')
    return offenders


def test_every_kill_primitive_is_marked_and_every_tree_kill_is_gated():
    violations, tree_sites, primitives = _audit()
    assert not violations, 'Kill-site coverage violations:\n' + '\n'.join(violations)
    # Non-vacuity: the audit must actually have seen the known sites.
    assert primitives >= 10, f'audit saw only {primitives} primitives (expected >= 10)'
    assert tree_sites >= 4, f'audit saw only {tree_sites} tree-kill sites (expected >= 4)'


def test_shell_scripts_kill_sites_are_reason_coded():
    offenders = _audit_shell_scripts()
    assert not offenders, 'Unallowlisted shell kill sites:\n' + '\n'.join(offenders)
    # Every dev allowlist entry must still be a real kill file (no dead entries).
    for rel in ('tools/spawn_matrix.py', 'benchmark/deepplanning/travelplanning/run.sh'):
        assert rel in _discover_py_files() or rel.endswith('.sh'), rel
    assert any('pkill' in ln for ln in _lines(os.path.join(ROOT, 'benchmark', 'deepplanning', 'travelplanning', 'run.sh')))


def test_watchdog_protected_probe_populates(tmp_path):
    """Runtime: the PROTECTED probe line, executed as batch, must populate.

    A textual check alone cannot see cmd re-parsing the PowerShell quoting
    into an empty PROTECTED (the gate then never fires). Run the exact
    probe line from start_watchdog.bat in a scratch .bat and require a
    non-empty chain of numeric PIDs.
    """
    import subprocess
    text = _lines(os.path.join(ROOT, 'start_watchdog.bat'))
    probe = next(ln for ln in text if 'Where-Object' in ln)
    scratch = tmp_path / 'probe.bat'
    scratch.write_text('@echo off\r\nset "PROTECTED="\r\n' + probe
                       + '\r\necho PROTECTED=%PROTECTED%\r\n', encoding='utf-8')
    out = subprocess.run(['cmd', '/c', str(scratch)], capture_output=True,
                         text=True, timeout=30).stdout
    line = next(ln for ln in out.splitlines() if ln.startswith('PROTECTED='))
    pids = line.split('=', 1)[1].split()
    assert pids and all(p.isdigit() for p in pids), f'PROTECTED probe empty/non-numeric: {out!r}'


def test_primitive_allowlist_entries_match_sites():
    """No dead allowlist entries: every (file, line) must be a real site."""
    for (rel, lineno), _reason in sorted(PRIMITIVE_ALLOWLIST.items()):
        lines = _lines(os.path.join(ROOT, *rel.split('/')))
        assert lines[lineno - 1].strip().endswith('.terminate()'), \
            f'PRIMITIVE_ALLOWLIST entry {rel}:{lineno} is not a .terminate() site'


def test_watchdog_kill_is_marked_and_single_pid():
    text = _lines(os.path.join(ROOT, 'start_watchdog.bat'))
    kill_idx = next((i for i, ln in enumerate(text)
                     if 'taskkill /f /pid' in ln.lower()), None)
    assert kill_idx is not None, 'watchdog taskkill /f /pid site not found'
    assert '/t' not in text[kill_idx].lower().replace('taskkill /f /pid', '')
    assert any(MARKER in ln for ln in text[:kill_idx]), \
        'watchdog taskkill has no preceding [ProcessKill] echo'
    # Self/ancestor gate: a PROTECTED (watchdog + ancestors) check must
    # precede the kill and skip protected PIDs.
    gate_idx = next((i for i, ln in enumerate(text) if 'PROTECTED' in ln), None)
    assert gate_idx is not None and gate_idx < kill_idx, \
        'watchdog taskkill has no self/ancestor PROTECTED gate before it'
    assert any('skipping' in ln.lower() for ln in text[:kill_idx]), \
        'watchdog gate has no skip branch for protected PIDs'


def _synthetic_check(path, src):
    tree = ast.parse(src)
    aliases = _subprocess_aliases(tree)
    violations, tree_sites, primitives = [], 0, 0
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            v, t, p = _check_function(path, src.splitlines(), func, aliases)
            violations.extend(v)
            tree_sites += t
            primitives += p
    return violations, tree_sites, primitives


class TestGatePinSynthetic:
    """Non-vacuity: new primitives, helper routing, and 10th-file scope."""

    def test_signal_zero_probe_exempt(self):
        v, _, p = _synthetic_check('agent_cascade/x.py',
                                   'import os\ndef f(pid):\n    os.kill(pid, 0)\n')
        assert v == [] and p == 0

    def test_unmarked_os_kill_flagged(self):
        v, _, p = _synthetic_check('agent_cascade/x.py',
                                   'import os\ndef f(pid):\n    os.kill(pid, 9)\n')
        assert len(v) == 1 and p == 1

    def test_popen_alias_pkill_flagged(self):
        v, _, p = _synthetic_check('agent_cascade/x.py',
                                   "from subprocess import Popen\ndef f():\n    Popen(['pkill', '-9', 'x'])\n")
        assert len(v) == 1 and p == 1

    def test_stop_process_flagged(self):
        v, _, _ = _synthetic_check('agent_cascade/x.py',
                                   "import subprocess\ndef f():\n    subprocess.run(['powershell', '-Command', 'Stop-Process -Id 1'])\n")
        assert len(v) == 1

    def test_terminate_process_flagged(self):
        v, _, _ = _synthetic_check('agent_cascade/x.py',
                                   'def f(h):\n    kernel.TerminateProcess(h, 1)\n')
        assert len(v) == 1

    def test_ungated_tree_kill_in_tenth_file_flagged(self):
        # A file outside the original 9-file list: discovery globs it, and
        # the checker flags an unmarked, ungated /T there.
        assert len(_discover_py_files()) > 9
        v, t, _ = _synthetic_check('agent_cascade/engine/new_module.py',
                                   "import subprocess\ndef f(pid):\n    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)])\n")
        assert t == 1 and len(v) == 2  # marker + gate

    def test_helper_routed_tree_kill_needs_marker_and_gate(self):
        src = ('def outer(pid):\n    def _taskkill(args):\n        pass\n'
               "    _taskkill(['taskkill', '/F', '/T', '/PID', str(pid)])\n")
        v, t, _ = _synthetic_check('agent_cascade/tools/media_backends/kobold_tts.py', src)
        assert t == 1 and len(v) == 2
        marked = ('def outer(pid):\n    def _taskkill(args):\n        pass\n'
                  '    log_process_kill("x", pid)\n    guarded_windows_descendants(pid, "x")\n'
                  "    _taskkill(['taskkill', '/F', '/T', '/PID', str(pid)])\n")
        v, _, _ = _synthetic_check('agent_cascade/tools/media_backends/kobold_tts.py', marked)
        assert v == []

    def test_gate_in_nested_function_does_not_count(self):
        src = ('import subprocess\ndef outer(pid):\n    def inner():\n        guarded_windows_descendants(pid, "x")\n'
               "    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)])\n")
        v, t, _ = _synthetic_check('agent_cascade/x.py', src)
        assert t == 1 and len(v) == 2
