"""BUG_0680: opt-in, side-effect-bounded import smoke-check in ``syntax_check``.

``syntax_check`` is parse-only, so module-level definition-order mistakes
(a dict literal referencing a constant defined later) parse cleanly, report
"Valid", and only blow up at the first real import (whole-suite collection
``NameError``). The ``import_check`` flag (default OFF) adds a bounded
``python -c "import <module>"`` probe:

* spawned ONLY when import_check is truthy AND the parse result is Valid AND
  lang == 'python' AND the suffix is .py/.pyw (a .pyi parses as python but is
  not runtime-importable and gets a labeled skip note instead);
* subprocess: sys.executable, cwd = package-root anchor (``python -c`` prepends
  cwd to sys.path, so no PYTHONPATH is set), PYTHONDONTWRITEBYTECODE=1, 20 s
  timeout, stderr traceback tail surfaced;
* the probe line is APPENDED after the parse verdict — never masks it — and
  default-OFF output must be byte-identical to the parse-only behavior.

Unit approach follows ``tests/test_syntax_check_force_as.py``: ``call()``
resolves the path via a per-invocation import of ``resolve_tool_path`` (patched
on its home module), and the probe's ``subprocess.run`` is monkeypatched on the
``syntax_check`` module for T1-T10 — EXCEPT T11, which drives a real
``sys.executable`` subprocess so an anchor/cwd/derivation wiring bug cannot
hide behind stubs.
"""

import os
import subprocess
import sys

import pytest

from agent_cascade.tools.custom import syntax_check as sc
from agent_cascade.utils import tool_path_resolver as tpr

VALID_PY = 'def f():\n    return 1\n'
SYNTAX_BAD_PY = 'def f(:\n'
BALANCED_JS = 'function f() { return 1; }\n'
# Parses cleanly (compile() only checks grammar) but raises NameError at import.
FORWARD_REF_PY = "D = {'x': MISSING_CONSTANT}\nMISSING_CONSTANT = 1\n"
TAIL = ('Traceback (most recent call last):\n'
        '  File "<string>", line 1, in <module>\n'
        '  File "mod.py", line 1, in <module>\n'
        '    D = {\'x\': MISSING_CONSTANT}\n'
        'NameError: name \'MISSING_CONSTANT\' is not defined')


@pytest.fixture
def record_probe(monkeypatch):
    """Record every subprocess.run call the probe makes; return the call list.

    The probe's only subprocess call site is ``subprocess.run`` in the
    syntax_check module — default-OFF tests assert this list stays EMPTY.
    """
    calls = []

    def _fake(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, '', '')

    monkeypatch.setattr(sc.subprocess, 'run', _fake)
    return calls


@pytest.fixture
def make_file(tmp_path, monkeypatch):
    """Factory writing a tmp file, with resolve_tool_path pointed at it.

    Mirrors tests/test_syntax_check_force_as.py — ``call()`` re-imports
    ``resolve_tool_path`` per invocation, so patching its home module redirects
    the next call with no real workspace resolution.
    """
    tool = sc.SyntaxCheck()

    def _make(name: str, content: str = ''):
        p = tmp_path / name
        p.write_text(content, encoding='utf-8')
        monkeypatch.setattr(
            tpr, 'resolve_tool_path',
            lambda rel, mode='ro', agent_pool=None: p,
        )
        return p

    return tool, _make


class TestDefaultOff:
    """T1: absent / explicit-false import_check must spawn zero subprocesses."""

    def test_absent_flag_spawns_no_subprocess(self, make_file, record_probe):
        tool, _make = make_file
        _make('a.py', VALID_PY)
        out = tool.call({'path': 'a.py'})
        assert record_probe == []          # the load-bearing default-OFF guard
        assert out == 'OK: a.py syntax valid (python, 2 lines)'  # byte-identical parse-only

    def test_explicit_false_spawns_no_subprocess(self, make_file, record_probe):
        tool, _make = make_file
        _make('a.py', VALID_PY)
        out = tool.call({'path': 'a.py', 'import_check': False})
        assert record_probe == []
        assert out == 'OK: a.py syntax valid (python, 2 lines)'


class TestProbeOnValidParse:
    """T2/T3: success and failure suffixes on a parse-valid python file."""

    def test_valid_import_appends_ok(self, make_file, monkeypatch):
        """T2: parse-valid + probe rc 0 → ' + import OK (<dotted>)' appended."""
        tool, _make = make_file
        _make('a.py', VALID_PY)
        monkeypatch.setattr(sc, '_run_import_probe',
                            lambda p: ' + import OK (a)')
        out = tool.call({'path': 'a.py', 'import_check': True})
        assert out == 'OK: a.py syntax valid (python, 2 lines) + import OK (a)'

    def test_module_level_name_error_caught_and_tail_surfaced(self, make_file, monkeypatch):
        """T3: parses OK but import raises NameError → labeled failure + symbol identity.

        The probe runner is a stub here; T11 repeats it with the REAL
        interpreter so the tail is proven to come from a real NameError.
        """
        tool, _make = make_file
        _make('mod.py', FORWARD_REF_PY)
        monkeypatch.setattr(sc, '_run_import_probe',
                            lambda p: ' — parse OK but IMPORT FAILED:\n' + TAIL)
        out = tool.call({'path': 'mod.py', 'import_check': True})
        assert 'syntax valid (python, 2 lines)' in out        # parse verdict not masked
        assert 'IMPORT FAILED' in out
        assert 'MISSING_CONSTANT' in out                       # identity of the surfaced error
        assert 'NameError' in out

    def test_flag_off_control_passes_parse_only(self, make_file, record_probe):
        """Same forward-ref fixture with the flag OFF stays green (parse-only control)."""
        tool, _make = make_file
        _make('mod.py', FORWARD_REF_PY)
        out = tool.call({'path': 'mod.py'})
        assert record_probe == []
        assert out == 'OK: mod.py syntax valid (python, 2 lines)'


class TestProbeGating:
    """T4/T5/T6/T8/T5b: probe must NOT spawn for non-python, parse failures, .pyi, bad stems, empty files."""

    def test_non_python_with_flag_is_skipped_silently(self, make_file, monkeypatch, record_probe):
        """T4: parse-valid .js with import_check=True → probe gate excludes it (no subprocess)."""
        tool, _make = make_file
        _make('a.js', BALANCED_JS)
        # Keep hermetic: stub the node gate so javascript parses Valid, isolating
        # the probe gate itself as the thing under test.
        monkeypatch.setattr(sc.shutil, 'which', lambda _n: r'C:\node\node.exe')
        monkeypatch.setattr(sc, '_run_node_check', lambda node, content: (0, ''))
        out = tool.call({'path': 'a.js', 'import_check': True})
        assert record_probe == []
        assert 'import' not in out.lower()

    def test_parse_failure_short_circuits_before_probe(self, make_file, record_probe):
        """T5: syntax error + import_check=True → existing ERROR only, probe never runs."""
        tool, _make = make_file
        _make('bad.py', SYNTAX_BAD_PY)
        out = tool.call({'path': 'bad.py', 'import_check': True})
        assert record_probe == []
        assert out.startswith('ERROR: bad.py syntax error (python)')

    def test_pyi_stub_is_rejected_with_note(self, make_file, record_probe):
        """T6: .pyi parses as python but is not runtime-importable → labeled skip, no subprocess."""
        tool, _make = make_file
        _make('stubs.pyi', 'x: int\n')
        out = tool.call({'path': 'stubs.pyi', 'import_check': True})
        assert record_probe == []
        assert 'syntax valid' in out                       # parse result preserved
        assert '.pyi stub files are not runtime-importable' in out

    def test_non_identifier_stem_rejected_with_note(self, make_file, record_probe):
        """T8: 'bad-name.py' has no importable module name → labeled skip, no subprocess."""
        tool, _make = make_file
        _make('bad-name.py', VALID_PY)
        out = tool.call({'path': 'bad-name.py', 'import_check': True})
        assert record_probe == []
        assert 'no importable module name could be derived' in out

    def test_empty_python_file_uses_existing_early_return(self, make_file, record_probe):
        """Empty .py + import_check=True hits the pre-existing 0-line early return — no probe.

        Pins that the probe does not bypass (or duplicate) the empty-content
        short-circuit at the top of call().
        """
        tool, _make = make_file
        _make('empty.py', '')
        out = tool.call({'path': 'empty.py', 'import_check': True})
        assert record_probe == []
        assert out == 'OK: empty.py syntax valid (python, 0 lines)'


class TestProbeFailurePaths:
    """T7: timeout / interpreter-launch failures are reported, never raised."""

    def test_timeout_is_reported_not_raised(self, make_file, monkeypatch):
        """T7: subprocess.TimeoutExpired → labeled timeout line, parse verdict intact."""
        tool, _make = make_file
        _make('slow.py', VALID_PY)

        def _boom(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, sc.IMPORT_PROBE_TIMEOUT)

        monkeypatch.setattr(sc.subprocess, 'run', _boom)
        out = tool.call({'path': 'slow.py', 'import_check': True})
        assert 'syntax valid (python, 2 lines)' in out
        assert 'timed out' in out

    def test_oserror_is_reported_not_raised(self, make_file, monkeypatch):
        """OSError spawning the interpreter → 'unavailable' line, no exception escape."""
        tool, _make = make_file
        _make('x.py', VALID_PY)
        monkeypatch.setattr(sc.subprocess, 'run',
                            lambda cmd, **kw: (_ for _ in ()).throw(OSError('spawn failed')))
        out = tool.call({'path': 'x.py', 'import_check': True})
        assert 'syntax valid (python, 2 lines)' in out
        assert 'unavailable' in out


class TestDerivation:
    """T9: _derive_importable_name unit matrix — pure function, no subprocess."""

    def test_nested_package_file(self, tmp_path):
        root = tmp_path / 'root'
        pkg = root / 'pkg' / 'sub'
        pkg.mkdir(parents=True)
        (root / 'pkg' / '__init__.py').write_text('', encoding='utf-8')
        (pkg / '__init__.py').write_text('', encoding='utf-8')
        mod = pkg / 'mod.py'
        mod.write_text('x = 1\n', encoding='utf-8')
        assert sc._derive_importable_name(mod) == ('pkg.sub.mod', root)

    def test_init_file_resolves_to_package_name(self, tmp_path):
        root = tmp_path / 'root'
        pkg = root / 'pkg' / 'sub'
        pkg.mkdir(parents=True)
        (root / 'pkg' / '__init__.py').write_text('', encoding='utf-8')
        init = pkg / '__init__.py'
        init.write_text('', encoding='utf-8')
        assert sc._derive_importable_name(init) == ('pkg.sub', root)

    def test_top_level_module_no_package(self, tmp_path):
        mod = tmp_path / 'solo.py'
        mod.write_text('x = 1\n', encoding='utf-8')
        assert sc._derive_importable_name(mod) == ('solo', tmp_path)

    def test_non_identifier_stem_returns_none(self, tmp_path):
        mod = tmp_path / 'bad-name.py'
        mod.write_text('x = 1\n', encoding='utf-8')
        assert sc._derive_importable_name(mod) is None

    def test_pyi_returns_none(self, tmp_path):
        stub = tmp_path / 'stubs.pyi'
        stub.write_text('x: int\n', encoding='utf-8')
        assert sc._derive_importable_name(stub) is None


class TestProbeBounds:
    """T10: the probe is launched with exactly the bounded-subprocess contract."""

    def test_probe_command_env_cwd_timeout(self, make_file, record_probe):
        tool, _make = make_file
        p = _make('b.py', VALID_PY)
        anchor = p.parent
        out = tool.call({'path': 'b.py', 'import_check': True})
        assert len(record_probe) == 1
        cmd, kw = record_probe[0]
        assert cmd == [sys.executable, '-c', 'import b']
        assert cmd[0] == sc.sys.executable
        assert kw['cwd'] == str(anchor)                      # cwd-only, no PYTHONPATH injection
        # Probe must neither inject nor strip PYTHONPATH: pass through whatever the
        # host has, so this is host-independent (not a latent CI/devcontainer flake).
        assert kw['env'].get('PYTHONPATH') == os.environ.get('PYTHONPATH')
        assert kw['env']['PYTHONDONTWRITEBYTECODE'] == '1'
        assert kw['capture_output'] is True and kw['text'] is True
        assert kw['timeout'] == sc.IMPORT_PROBE_TIMEOUT
        assert 'import OK (b)' in out


class TestStderrTrimming:
    """Transport-level pins for _run_import_probe failure output (review findings 1 & 2)."""

    @staticmethod
    def _fake_run(rc, stderr):
        """Return (factory, calls). The fake honors nothing but the canned result."""
        calls = []

        def _fake(cmd, **kw):
            calls.append(kw)
            return subprocess.CompletedProcess(cmd, rc, '', stderr)

        return _fake, calls

    def test_errors_replace_passed(self, tmp_path, monkeypatch):
        """Finding 1: text-mode capture must use errors='replace' so a non-ASCII stderr
        line cannot raise UnicodeDecodeError (a ValueError) and mask the parse verdict."""
        p = tmp_path / 't.py'
        p.write_text('x = 1\n', encoding='utf-8')
        fake, calls = self._fake_run(1, 'boom')
        monkeypatch.setattr(sc.subprocess, 'run', fake)
        out = sc._run_import_probe(p)
        assert 'IMPORT FAILED' in out
        assert calls[0]['errors'] == 'replace'

    def test_char_budget_fires_below_line_limit(self, tmp_path, monkeypatch):
        """Finding 2: the char bound is independent of the line-count bound — a <=15-line
        stderr whose combined length exceeds IMPORT_PROBE_STDERR_TAIL_CHARS is trimmed,
        keeping the most recent (most diagnostic) lines and disclosing the elision."""
        p = tmp_path / 't.py'
        p.write_text('x = 1\n', encoding='utf-8')
        # Four oversized lines: 4 <= IMPORT_PROBE_STDERR_TAIL_LINES but combined > CHAR budget.
        lines = [f'LINE{i} {'x' * 400}' for i in range(4)]
        fake, _ = self._fake_run(1, '\n'.join(lines))
        monkeypatch.setattr(sc.subprocess, 'run', fake)
        out = sc._run_import_probe(p)
        assert '... (traceback trimmed) ...' in out
        assert 'LINE0' not in out                         # oldest dropped first
        assert 'LINE3' in out                             # most recent (diagnostic) kept


class TestRealSubprocessIntegration:
    """T11: real sys.executable through the full derivation→anchor→cwd→import wiring.

    Stubs cannot catch an anchor/cwd bug — this runs the actual interpreter.
    """

    def test_forward_ref_nameerror_surfaces_via_real_import(self, tmp_path, monkeypatch):
        pkg = tmp_path / 'realpkg'
        pkg.mkdir()
        (pkg / '__init__.py').write_text('', encoding='utf-8')
        mod = pkg / 'mod.py'
        mod.write_text(FORWARD_REF_PY, encoding='utf-8')
        monkeypatch.setattr(
            tpr, 'resolve_tool_path',
            lambda rel, mode='ro', agent_pool=None: mod,
        )
        tool = sc.SyntaxCheck()
        out = tool.call({'path': 'realpkg/mod.py', 'import_check': True})
        assert 'syntax valid (python, 2 lines)' in out           # parse verdict preserved
        assert 'IMPORT FAILED' in out
        assert 'MISSING_CONSTANT' in out                          # symbol identity from the REAL traceback
        assert 'NameError' in out
        assert 'realpkg.mod' in out                               # derivation produced the full dotted name
        # PYTHONDONTWRITEBYTECODE honored: probe must not leave bytecode behind.
        assert not (pkg / '__pycache__').exists()
