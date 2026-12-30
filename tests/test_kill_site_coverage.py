"""Kill-site coverage: every kill primitive is marked, every ``/T`` is gated.

AST-based invariant over the known kill modules. For each enclosing function:

* every kill primitive (``taskkill`` / ``docker kill`` subprocess call,
  ``.kill()`` / ``.terminate()``, ``os.kill`` / ``os.killpg``) must be
  preceded in the same function by a ``[ProcessKill]`` marker (or a
  ``log_process_kill`` call) — except calls into the ``_run_taskkill``
  chokepoint, which emits its own marker, and the graceful SIGINT
  ``killpg`` interrupt;
* every tree kill (``taskkill ... /T`` argv, or ``_run_taskkill(...,
  tree=True)``) must be preceded in the same function by a
  protected-closure check (``build_protected_kill_pids`` /
  ``guarded_windows_descendants`` / ``_tree_flag_safe`` /
  ``_ppid_closure_contains_any`` / ``tree_flag_safe``), because ``/T``
  resolves the tree inside taskkill with no exclusion support.

The watchdog batch file is checked textually: its single-PID kill must be
preceded by a ``[ProcessKill]`` echo and must not use ``/T``.

Matching is on function names / string literals, never line numbers, so
refactors that keep the invariants green stay green. Removing a marker or
a gate from any site turns this test red.
"""

import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PY_FILES = [
    'agent_cascade/operation_manager/shell.py',
    'agent_cascade/shell_utils.py',
    'agent_cascade/async_shell_pkg/cli_agent_tracker.py',
    'agent_cascade/async_shell_pkg/task.py',
    'agent_cascade/async_shell_pkg/tracker.py',
    'agent_cascade/async_shell_pkg/windows.py',
    'agent_cascade/pool/slots.py',
    'agent_cascade/tools/media_backends/kobold_tts.py',
    'agent_cascade/tools/media_backends/comfyui_server.py',
]

GATE_TOKENS = (
    'build_protected_kill_pids',
    'guarded_windows_descendants',
    '_tree_flag_safe',
    '_ppid_closure_contains_any',
    'tree_flag_safe',
    '_tree_kill_is_safe',
)

MARKER = '[ProcessKill]'


def _lines(path):
    with open(path, encoding='utf-8', errors='replace') as fh:
        return fh.read().splitlines()


def _preceding(lines, func, lineno):
    """Source lines inside ``func`` strictly before ``lineno`` (1-based)."""
    return '\n'.join(lines[func.lineno - 1:lineno - 1])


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


def _is_subprocess_run(node):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ('run', 'Popen')
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == 'subprocess')


def _check_function(path, lines, func):
    """Return (violations, tree_site_count, primitive_count) for one function."""
    violations, tree_sites, primitives = [], 0, 0

    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        before = _preceding(lines, func, node.lineno)

        # Chokepoint call: marker is emitted inside _run_taskkill itself.
        if isinstance(node.func, ast.Name) and node.func.id == '_run_taskkill':
            tree_kw = next((kw for kw in node.keywords if kw.arg == 'tree'), None)
            if tree_kw is not None and isinstance(tree_kw.value, ast.Constant) \
                    and tree_kw.value.value is True:
                tree_sites += 1
                if not any(tok in before for tok in GATE_TOKENS):
                    violations.append(
                        f'{path}:{node.lineno} _run_taskkill(tree=True) in '
                        f'{func.name} with no preceding protected-closure gate')
            continue

        # subprocess taskkill / docker kill (literal argv or assigned variable)
        if _is_subprocess_run(node) and node.args:
            argv = _argv_literals(node.args[0])
            if not argv and isinstance(node.args[0], ast.Name):
                argv = _assigned_argv(func, node.args[0].id)
            is_taskkill = 'taskkill' in argv
            is_docker_kill = 'docker' in argv and 'kill' in argv
            if is_taskkill or is_docker_kill:
                primitives += 1
                if MARKER not in before and 'log_process_kill' not in before:
                    violations.append(
                        f'{path}:{node.lineno} {'taskkill' if is_taskkill else 'docker kill'} '
                        f'in {func.name} with no preceding [ProcessKill] marker')
                if is_taskkill and '/T' in argv:
                    tree_sites += 1
                    if not any(tok in before for tok in GATE_TOKENS):
                        violations.append(
                            f'{path}:{node.lineno} taskkill /T in {func.name} '
                            f'with no preceding protected-closure gate')
            continue

        # os.kill / os.killpg (graceful SIGINT interrupt is exempt)
        if (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'os' and node.func.attr in ('kill', 'killpg')):
            if node.func.attr == 'killpg' and any('SIGINT' in ast.dump(a) for a in node.args):
                continue
            primitives += 1
            if MARKER not in before and 'log_process_kill' not in before:
                violations.append(
                    f'{path}:{node.lineno} os.{node.func.attr} in {func.name} '
                    f'with no preceding [ProcessKill] marker')
            continue

        # Handle-only .kill() / .terminate() on a Popen-like object.
        if isinstance(node.func, ast.Attribute) and node.func.attr in ('kill', 'terminate'):
            primitives += 1
            if MARKER not in before and 'log_process_kill' not in before:
                violations.append(
                    f'{path}:{node.lineno} .{node.func.attr}() in {func.name} '
                    f'with no preceding [ProcessKill] marker')

    return violations, tree_sites, primitives


def _audit():
    violations, tree_sites, primitives = [], 0, 0
    for rel in PY_FILES:
        path = os.path.join(ROOT, rel)
        lines = _lines(path)
        tree = ast.parse('\n'.join(lines), filename=rel)
        for func in ast.walk(tree):
            if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                v, t, p = _check_function(rel, lines, func)
                violations.extend(v)
                tree_sites += t
                primitives += p
    return violations, tree_sites, primitives


def test_every_kill_primitive_is_marked_and_every_tree_kill_is_gated():
    violations, tree_sites, primitives = _audit()
    assert not violations, 'Kill-site coverage violations:\n' + '\n'.join(violations)
    # Non-vacuity: the audit must actually have seen the known sites.
    assert primitives >= 10, f'audit saw only {primitives} primitives (expected >= 10)'
    assert tree_sites >= 4, f'audit saw only {tree_sites} tree-kill sites (expected >= 4)'


def test_watchdog_kill_is_marked_and_single_pid():
    text = _lines(os.path.join(ROOT, 'start_watchdog.bat'))
    kill_idx = next((i for i, ln in enumerate(text)
                     if 'taskkill /f /pid' in ln.lower()), None)
    assert kill_idx is not None, 'watchdog taskkill /f /pid site not found'
    assert '/t' not in text[kill_idx].lower().replace('taskkill /f /pid', '')
    assert any(MARKER in ln for ln in text[:kill_idx]), \
        'watchdog taskkill has no preceding [ProcessKill] echo'
