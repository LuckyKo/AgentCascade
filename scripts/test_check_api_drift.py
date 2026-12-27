import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).with_name('check_api_drift.py')
_spec = importlib.util.spec_from_file_location('check_api_drift', _SCRIPT)
cad = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cad)


def _tool(parameters, call):
    cls = type('FakeTool', (), {'parameters': parameters, 'call': call})
    return cls


def _kinds(findings):
    return [(f['param'], f['kind']) for f in findings]


# 1. Clean envelope tool
def test_clean_envelope():
    cls = _tool({'type': 'object', 'properties': {'code': {}}, 'required': ['code']},
                lambda self, params, **kwargs: None)
    assert cad.check_tool('clean_env', cls) == ([], [])


# 2. Clean named-mode tool
def test_clean_named():
    def call(self, a, b=1):
        return None
    cls = _tool({'type': 'object', 'properties': {'a': {}, 'b': {}}, 'required': ['a']}, call)
    assert cad.check_tool('clean_named', cls) == ([], [])


# 3. Kind N-a: advertised-but-rejected
def test_advertised_rejected():
    def call(self, a, b=1):
        return None
    cls = _tool({'type': 'object', 'properties': {'a': {}, 'b': {}, 'c': {}}, 'required': ['a']}, call)
    drift, warnings = cad.check_tool('na', cls)
    assert _kinds(drift) == [('c', 'advertised_rejected')]
    assert warnings == []


# 4. Kind N-b: required-but-omitted
def test_required_omitted():
    def call(self, a):
        return None
    cls = _tool({'type': 'object', 'properties': {'a': {}}, 'required': []}, call)
    drift, _ = cad.check_tool('nb', cls)
    assert _kinds(drift) == [('a', 'required_omitted')]


# 5. Kind (c) allowlisted -> suppressed entirely (0 net warnings, plan §6)
def test_undocumented_allowlisted_suppressed():
    def call(self, a, files=None):
        return None
    cls = _tool({'type': 'object', 'properties': {'a': {}}, 'required': ['a']}, call)
    assert cad.check_tool('allow', cls) == ([], [])


# 6. Kind (c) NOT allowlisted -> warns (no silent grandfathering)
def test_undocumented_unallowlisted_warns():
    def call(self, a, mystery=1):
        return None
    cls = _tool({'type': 'object', 'properties': {'a': {}}, 'required': ['a']}, call)
    drift, warnings = cad.check_tool('myst', cls)
    assert drift == []
    assert _kinds(warnings) == [('mystery', 'undocumented_optional')]


# 7. Envelope missing **kwargs -> FAIL
def test_envelope_missing_var_kwargs():
    cls = _tool({'type': 'object', 'properties': {'code': {}}, 'required': ['code']},
                lambda self, params: None)
    drift, _ = cad.check_tool('no_kw', cls)
    assert _kinds(drift) == [('params', 'missing_var_kwargs')]


# Envelope **kwargs-drop variant: named extra without **kwargs still fails
def test_envelope_kwargs_drop_with_named_extra():
    def call(self, params, files=None):
        return None
    cls = _tool({'type': 'object', 'properties': {}, 'required': []}, call)
    drift, warnings = cad.check_tool('drop', cls)
    assert _kinds(drift) == [('params', 'missing_var_kwargs')]
    assert warnings == []  # files is allowlisted


# 8. Schema-internal: required not in properties
def test_schema_internal_required_not_in_properties():
    cls = _tool({'type': 'object', 'properties': {}, 'required': ['a']},
                lambda self, params, **kwargs: None)
    drift, _ = cad.check_tool('bad_schema', cls)
    assert _kinds(drift) == [('a', 'schema_internal')]


def test_schema_internal_legacy_list_form():
    cls = _tool([{'name': 'a', 'required': True}, {'name': 'b'}],
                lambda self, params, **kwargs: None)
    assert cad.check_tool('legacy', cls) == ([], [])


def test_var_positional_warns():
    def call(self, *args, **kwargs):
        return None
    cls = _tool({'type': 'object', 'properties': {}, 'required': []}, call)
    _, warnings = cad.check_tool('varpos', cls)
    assert any(k == 'var_positional' for _, k in _kinds(warnings))


def test_proxy_and_sentinel_constants():
    assert cad.PROXY_TOOLS == {'call_agent', 'call_cli_agent', 'dismiss_agent'}
    assert '__all_mcp_tools__' in cad.SENTINEL_TOOLS
    assert set(cad.KNOWN_RUNTIME_KWARGS) == {'files', 'timeout', 'docs'}


# 9/10. Live-tree smoke: run as subprocess for a clean registry state.
def test_live_tree_clean():
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), '--json'],
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    res = json.loads(proc.stdout)
    assert isinstance(res['exit'], int) and res['exit'] == 0
    assert res['drift'] == []
    assert res['tools_checked'] >= 37
    assert set(res['proxy_skipped']) == {'call_agent', 'call_cli_agent', 'dismiss_agent'}
    assert res['mcp_out_of_scope'] is True


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def test_main_exit_1_and_mcp_manager_skipped(tmp_path):
    root = tmp_path / 'repo'
    _write(root / 'agent_cascade' / '__init__.py', '')
    _write(root / 'agent_cascade' / 'tools' / '__init__.py', '')
    _write(root / 'agent_cascade' / 'tools' / 'base.py', """
TOOL_REGISTRY = {}
class BaseTool: pass
def register_tool(name):
    def deco(cls):
        TOOL_REGISTRY[name] = cls
        return cls
    return deco
""")
    _write(root / 'agent_cascade' / 'tools' / 'drifting.py', """
from agent_cascade.tools.base import BaseTool, register_tool
@register_tool("drifting")
class Drifting(BaseTool):
    parameters = {"type": "object", "properties": {"a": {}}, "required": []}
    def call(self, a):
        return None
""")
    # Must be skipped by the stem guard; if imported, this raises.
    _write(root / 'agent_cascade' / 'tools' / 'mcp_manager.py', "raise RuntimeError('imported!')\n")
    _write(root / 'agent_cascade' / 'prompts' / '__init__.py', '')
    _write(root / 'agent_cascade' / 'prompts' / 'dna.py',
           "TOOL_METADATA = {n: {'description': 'x', 'parameters': {'a': 'A'}} for n in ('call_agent', 'call_cli_agent', 'dismiss_agent')}\n")
    _write(root / 'agent_cascade' / 'tools' / '_agent_instance_proxy.py', """
def _build_schema_from_metadata(name, entry):
    return {"parameters": {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}}
""")
    proc = subprocess.run([sys.executable, str(_SCRIPT), '--root', str(root), '--json'],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 1, proc.stderr + proc.stdout
    res = json.loads(proc.stdout)
    assert res['exit'] == 1 and res['tools_checked'] == 1
    assert ('a', 'required_omitted') in [(f['param'], f['kind']) for f in res['drift']]
    assert not any(f['tool'] == 'agent_cascade.tools.mcp_manager' for f in res['warnings'])


def test_live_tree_human_exit_zero():
    proc = subprocess.run([sys.executable, str(_SCRIPT)], capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert 'exit 0' in proc.stdout
