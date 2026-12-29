import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

# Each full-registry census run imports the entire tool tree in a fresh
# interpreter, so several such runs overlapping can exceed the RAM guard.
# These markers co-locate them onto one worker under `--dist loadgroup`;
# the repo's default scheduler (`-n auto` / load) treats them as advisory, so
# the practical lever on a memory-tight host is capping `-n` (see lesson
# ac-focused-pytest-ram-guard-override).
_HEAVY = 'tool_census_registry'

_SCRIPT = Path(__file__).with_name('tool_census.py')
_spec = importlib.util.spec_from_file_location('tool_census', _SCRIPT)
tc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tc)


def _tool(parameters, call):
    return type('FakeTool', (), {'parameters': parameters, 'call': call})


def _schema(cls, name='fake'):
    return tc.census_tool(name, cls)['schema']


def _flags(name, cls):
    return tc._flags(tc.census_tool(name, cls))


# --- census_tool: envelope modes -------------------------------------------

def test_pure_envelope():
    cls = _tool({'type': 'object', 'properties': {'code': {}}, 'required': ['code']},
                lambda self, params, **kwargs: None)
    rec = tc.census_tool('pure_env', cls)
    assert rec['mode'] == 'envelope'
    assert rec['signature_shape'] == ['params', '**kwargs']
    assert rec['named_extras'] == 0
    assert rec['has_var_kwargs'] is True
    assert _flags('pure_env', cls) == []


def test_envelope_with_named_extras():
    def call(self, params, files=None, timeout=30, **kwargs):
        return None
    cls = _tool({'type': 'object', 'properties': {'code': {}}, 'required': []}, call)
    rec = tc.census_tool('extras', cls)
    assert rec['mode'] == 'envelope'
    assert rec['signature_shape'] == ['params', 'files=default', 'timeout=default', '**kwargs']
    assert rec['named_extras'] == 2


def test_named_mode():
    def call(self, a, b=1):
        return None
    cls = _tool({'type': 'object', 'properties': {'a': {}, 'b': {}}, 'required': ['a']}, call)
    rec = tc.census_tool('named', cls)
    assert rec['mode'] == 'named'
    assert rec['signature_shape'] == ['a', 'b=default']
    assert rec['named_extras'] == 2


def test_envelope_missing_var_kwargs_flagged():
    cls = _tool({'type': 'object', 'properties': {'code': {}}, 'required': ['code']},
                lambda self, params: None)
    rec = tc.census_tool('no_kw', cls)
    assert rec['mode'] == 'envelope'
    assert rec['has_var_kwargs'] is False
    assert _flags('no_kw', cls) == ['NO_VAR_KWARGS']


# --- census_tool: schema shape ---------------------------------------------

def test_required_not_subset_flagged():
    cls = _tool({'type': 'object', 'properties': {}, 'required': ['a']},
                lambda self, params, **kwargs: None)
    schema = _schema(cls)
    assert schema['required_subset_of_properties'] is False
    assert _flags('bad', cls) == ['NOT_SUBSET']


def test_additional_properties_present_and_absent():
    present = _tool({'type': 'object', 'properties': {'a': {}}, 'required': [],
                     'additionalProperties': False},
                    lambda self, params, **kwargs: None)
    absent = _tool({'type': 'object', 'properties': {'a': {}}, 'required': []},
                   lambda self, params, **kwargs: None)
    assert _schema(present)['additional_properties_present'] is True
    assert _schema(present)['additional_properties'] is False
    assert _schema(absent)['additional_properties_present'] is False
    assert _schema(absent)['additional_properties'] is None


def test_legacy_list_form_schema_shape():
    cls = _tool([{'name': 'a', 'required': True}, {'name': 'b'}],
                lambda self, params, **kwargs: None)
    schema = _schema(cls)
    assert schema['parameters_form'] == 'list'
    assert schema['properties_count'] == 2
    assert schema['required'] == ['a']
    assert schema['required_subset_of_properties'] is True


def test_missing_parameters_form():
    cls = type('FakeTool', (), {'call': lambda self, params, **kwargs: None})
    assert _schema(cls)['parameters_form'] == 'missing'


# --- classify_skip ---------------------------------------------------------

def test_classify_skip_proxy_and_sentinel():
    proxy_name = next(iter(tc.drift.PROXY_TOOLS))
    sentinel_name = next(iter(tc.drift.SENTINEL_TOOLS))
    assert tc.classify_skip(proxy_name, object()) == 'proxy'
    assert tc.classify_skip(sentinel_name, object()) == 'sentinel'


def test_classify_skip_non_tool_and_none():
    no_call = type('NoCall', (), {})
    assert tc.classify_skip('whatever', no_call) == 'non-tool'
    good = _tool({}, lambda self, params, **kwargs: None)
    assert tc.classify_skip('good', good) is None


def test_census_tool_returns_skip_mode():
    sentinel_name = next(iter(tc.drift.SENTINEL_TOOLS))
    assert tc.census_tool(sentinel_name, object())['mode'] == 'sentinel'


# --- summarize -------------------------------------------------------------

def test_summarize_reconciles_and_splits():
    records = [
        tc.census_tool('a', _tool({}, lambda self, params, **kwargs: None)),
        tc.census_tool('b', _tool({}, lambda self, params: None)),           # envelope w/extras=0
        tc.census_tool('c', _tool({}, lambda self, params, files=None, **kwargs: None)),  # extras=1
        tc.census_tool('d', _tool({}, lambda self, a: None)),                # named
    ]
    s = tc._summarize(records)
    assert s['registered'] == len(records)
    assert s['checked'] == 4
    assert s['envelope'] == 3
    assert s['named'] == 1
    assert s['pure_envelope'] + s['envelope_with_extras'] == s['envelope']
    assert s['pure_envelope'] == 2 and s['envelope_with_extras'] == 1


def test_summarize_buckets_skips():
    proxy = next(iter(tc.drift.PROXY_TOOLS))
    sentinel = next(iter(tc.drift.SENTINEL_TOOLS))
    records = [
        tc.census_tool('checked', _tool({}, lambda self, params, **kwargs: None)),
        tc.census_tool(proxy, object()),                          # proxy
        tc.census_tool(sentinel, object()),                       # sentinel
        tc.census_tool('no_call', type('NoCall', (), {})),        # non-tool
    ]
    s = tc._summarize(records)
    assert s['checked'] == 1
    assert s['proxy_skipped'] == 1
    assert sorted(s['skipped']) == sorted([sentinel, 'no_call'])
    # Non-vacuous invariant: the skip terms are genuinely non-zero here.
    assert s['registered'] == s['checked'] + s['proxy_skipped'] + len(s['skipped'])
    assert s['proxy_skipped'] == 1 and len(s['skipped']) == 2


# --- end-to-end on the live registry ---------------------------------------

def _run(args, root=None, cwd=str(Path(__file__).resolve().parents[1]), timeout=300):
    cmd = [sys.executable, str(_SCRIPT)] + (['--root', str(root)] if root else []) + args
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)


@pytest.mark.xdist_group(name=_HEAVY)
def test_live_census_json_reconciles():
    proc = _run(['--json'])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    s = data['summary']
    assert s['registered'] == s['checked'] + s['proxy_skipped'] + len(s['skipped'])
    assert s['pure_envelope'] + s['envelope_with_extras'] == s['envelope']
    assert len(data['import_modules']) > 0
    assert 'agent_cascade.tools.custom.file_ops' in data['import_modules']
    checked = [r for r in data['records'] if r['mode'] in ('envelope', 'named')]
    assert len(checked) == s['checked']
    assert all(r['mode'] in ('envelope', 'named') for r in checked)


@pytest.mark.xdist_group(name=_HEAVY)
def test_human_output_has_import_list():
    proc = _run([])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert 'import_modules=' in proc.stdout


@pytest.mark.xdist_group(name=_HEAVY)
def test_list_imports_echoes_to_stderr():
    proc = _run(['--list-imports'])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert 'import_modules=' in proc.stderr
    assert 'agent_cascade.tools.custom.file_ops' in proc.stderr


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def test_anomaly_census_still_exits_zero(tmp_path):
    """Census is an answer, not a verdict: a required-not-subset tool must not
    fail the run; it is reported as a flag while main() returns 0."""
    root = tmp_path / 'repo'
    _write(root / 'agent_cascade' / '__init__.py', '')
    _write(root / 'agent_cascade' / 'tools' / '__init__.py', '')
    _write(root / 'agent_cascade' / 'tools' / 'base.py', """
TOOL_REGISTRY = {}
def register_tool(name):
    def deco(cls):
        TOOL_REGISTRY[name] = cls
        return cls
    return deco
""")
    _write(root / 'agent_cascade' / 'tools' / 'anomaly.py', """
from agent_cascade.tools.base import register_tool
@register_tool("not_subset")
class NotSubset:
    parameters = {"type": "object", "properties": {}, "required": ["a"]}
    def call(self, params, **kwargs):
        return None
""")
    proc = _run(['--json'], root=root)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    assert data['summary']['checked'] == 1
    assert data['summary']['required_not_subset'] == 1
    rec = data['records'][0]
    assert rec['mode'] == 'envelope'
    assert rec['schema']['required_subset_of_properties'] is False


def test_bad_root_exits_2(tmp_path):
    proc = _run([], root=tmp_path / 'nope')
    assert proc.returncode == 2
    assert 'agent_cascade/tools not found' in proc.stderr


@pytest.mark.xdist_group(name=_HEAVY)
def test_json_list_imports_keeps_stdout_pure_json():
    proc = _run(['--json', '--list-imports'])
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)          # stdout must remain parseable JSON
    assert 'import_modules' in data
    assert 'import_modules=' in proc.stderr  # echo routed to stderr
