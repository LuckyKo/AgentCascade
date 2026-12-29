#!/usr/bin/env python3
"""Validate tool schemas against ``call()`` signatures (BUG_0736).

Read-only: tools are never instantiated.  Enumeration imports the
``agent_cascade/tools`` package modules, reads the ``TOOL_REGISTRY``
class mapping, then inspects each class's ``parameters`` attribute and
``inspect.signature(cls.call)``.

Dual-mode convention (verified against the live tree):

* ENVELOPE mode -- ``call(self, params, **kwargs)``: the model's whole
  argument dict arrives as ``params`` and runtime kwargs arrive
  separately, so schema properties need not appear as named ``call()``
  args.  A missing ``**kwargs`` is a failure (framework kwargs would
  raise ``TypeError``); undocumented named params are warnings.
* NAMED mode -- first param is not named ``params``: schema properties
  must map to named ``call()`` params.  Advertised-but-rejected and
  required-but-omitted params are failures.

This makes a naive property-vs-named-arg comparison structurally empty
on the envelope tree; the dual-mode check above is the real drift
signal.  Proxy tools (``call_agent`` / ``call_cli_agent`` /
``dismiss_agent``) have no real ``call()`` and are signature-skipped
(their schema comes from ``TOOL_METADATA``).  MCP tools are
runtime-generated and out of scope.  ``additionalProperties`` is not
modelled: it is optional metadata, not a drift signal here.

Exit codes: 0 clean (warnings allowed), 1 drift (or any warning under
``--strict``; import failures give 2 under ``--strict``), 2 usage/IO
error (e.g. package tree unreadable).
"""

import argparse
import importlib
import inspect
import json
import sys
from collections import Counter
from pathlib import Path

PROXY_TOOLS = frozenset({'call_agent', 'call_cli_agent', 'dismiss_agent'})
SENTINEL_TOOLS = frozenset({'__all_mcp_tools__'})

# Framework-injected named params that are correctly absent from the
# model-facing schema.  Explicit, greppable allowlist -- not silent
# grandfathering: any other undocumented named param still warns.
KNOWN_RUNTIME_KWARGS = {
    'files': 'BaseToolWithFileAccess file-staging arg (framework-injected, not a model param)',
    'timeout': 'code_interpreter internal override for _resolve_execution_budget (not a model param)',
    'docs': 'BaseSearch.search arg (internal, not a model param)',
}

_SKIP_MODULE_NAMES = frozenset({'__init__', 'mcp_manager', '_agent_instance_proxy'})


def _finding(tool, param, kind, detail):
    return {'tool': tool, 'param': param, 'kind': kind, 'detail': detail}


def _normalize_schema(parameters):
    """Return (properties, required, errors) for a ``parameters`` value.

    Accepts the dict form and the legacy list-of-{name, required} form.
    ``errors`` is a list of (param, detail) schema-internal violations.
    """
    if isinstance(parameters, dict):
        errors = []
        if 'type' in parameters and parameters['type'] != 'object':
            errors.append(('', f"parameters.type is {parameters['type']!r}, expected 'object'"))
        props = parameters.get('properties')
        if not isinstance(props, dict):
            errors.append(('', 'parameters.properties missing or not a dict'))
            props = {}
        required = parameters.get('required', [])
        if not isinstance(required, list):
            errors.append(('', 'parameters.required is not a list'))
            required = []
        for name in required:
            if name not in ('params', 'self') and name not in props:
                errors.append((name, f"required param {name!r} not in properties"))
        return props, list(required), errors
    if isinstance(parameters, list):
        errors, props, required = [], {}, []
        for entry in parameters:
            if not isinstance(entry, dict) or 'name' not in entry:
                errors.append(('', f"malformed legacy schema entry: {entry!r}"))
                continue
            props[entry['name']] = {}
            if entry.get('required'):
                required.append(entry['name'])
        return props, required, errors
    return {}, [], [('', f"parameters is {type(parameters).__name__}, expected dict")]


def check_schema_internal(name, parameters):
    """Schema-internal consistency findings (failures)."""
    _, _, errors = _normalize_schema(parameters)
    return [_finding(name, param, 'schema_internal', detail) for param, detail in errors]


def check_tool(name, cls):
    """Return (drift, warnings) for one registered tool class.

    Never instantiates ``cls``; reads ``cls.parameters`` and
    ``inspect.signature(cls.call)`` only.
    """
    drift, warnings = [], []
    drift.extend(check_schema_internal(name, getattr(cls, 'parameters', None)))
    try:
        sig = inspect.signature(cls.call)
    except (TypeError, ValueError) as exc:
        warnings.append(_finding(name, '', 'signature_error', f"inspect.signature failed: {exc}"))
        return drift, warnings

    params = list(sig.parameters.values())
    if params and params[0].name == 'self':
        params = params[1:]
    if not params:
        warnings.append(_finding(name, '', 'signature_error', 'call() has no parameters'))
        return drift, warnings

    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    for p in params:
        if p.kind is inspect.Parameter.VAR_POSITIONAL:
            warnings.append(_finding(name, p.name, 'var_positional', '*args is un-enumerable'))
    named = [p for p in params if p.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.KEYWORD_ONLY)]

    if not any(p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                          inspect.Parameter.POSITIONAL_ONLY) for p in params):
        warnings.append(_finding(name, '', 'no_positional_carrier',
                                 'call() has no positional carrier for the dispatched params dict'))
    first = params[0]
    is_envelope = first.name == 'params' and first.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.POSITIONAL_ONLY)

    if is_envelope:
        if not has_var_kw:
            drift.append(_finding(name, 'params', 'missing_var_kwargs',
                                  'envelope call() lacks **kwargs; framework runtime kwargs would raise TypeError'))
        props, _, _ = _normalize_schema(getattr(cls, 'parameters', None))
        for p in named[1:]:  # skip params itself
            if p.name in props or p.name in KNOWN_RUNTIME_KWARGS:
                continue
            if p.default is inspect.Parameter.empty:
                warnings.append(_finding(name, p.name, 'undocumented_optional',
                                         'named param without default, absent from schema properties'))
            else:
                warnings.append(_finding(name, p.name, 'undocumented_optional',
                                         'optional named param absent from schema properties'))
        return drift, warnings

    # Named mode.
    props, required, _ = _normalize_schema(getattr(cls, 'parameters', None))
    names = {p.name for p in named}
    if not has_var_kw:
        for prop in sorted(props):
            if prop not in names:
                drift.append(_finding(name, prop, 'advertised_rejected',
                                      'schema property has no matching call() param'))
    for p in named:
        if p.name in ('params', 'self'):
            continue
        if p.default is inspect.Parameter.empty:
            if p.name not in required:
                drift.append(_finding(name, p.name, 'required_omitted',
                                      'required call() param not in schema required'))
        elif p.name not in props and p.name not in KNOWN_RUNTIME_KWARGS:
            warnings.append(_finding(name, p.name, 'undocumented_optional',
                                     'optional named param absent from schema properties'))
    return drift, warnings


def collect_tools(root, return_modules=False):
    """Import tool modules under ``root``; return (registry, import_errors).

    When ``return_modules`` is true, the third element is the ordered list of
    dotted module names that passed the skip guards, so a caller that needs
    the import set for reproducibility does not duplicate this walk and its
    skip rules.

    Guarded per-module walk of ``agent_cascade/tools`` so one bad module
    is recorded, not fatal.  ``resource/`` holds kernel-init scripts,
    not tools, and is skipped.
    """
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    tools_dir = Path(root) / 'agent_cascade' / 'tools'
    modules = []
    for path in sorted(tools_dir.rglob('*.py')):
        if path.stem in _SKIP_MODULE_NAMES or path.stem.startswith('test'):
            continue
        if 'resource' in path.relative_to(tools_dir).parts:
            continue
        modules.append('.'.join(path.relative_to(root).with_suffix('').parts))
    import_errors = []
    for mod in modules:
        try:
            importlib.import_module(mod)
        except Exception as exc:  # noqa: BLE001 - one bad module must not kill the walk
            import_errors.append(_finding(mod, '', 'import_error', f"{type(exc).__name__}: {exc}"))
    from agent_cascade.tools.base import TOOL_REGISTRY
    if return_modules:
        return dict(TOOL_REGISTRY), import_errors, modules
    return dict(TOOL_REGISTRY), import_errors


def _check_proxy_schemas():
    """Schema-internal check on proxy schemas built from TOOL_METADATA."""
    try:
        from agent_cascade.prompts.dna import TOOL_METADATA
        from agent_cascade.tools._agent_instance_proxy import _build_schema_from_metadata
    except Exception as exc:  # noqa: BLE001
        return [_finding('proxy', '', 'import_error', f"proxy schema import failed: {exc}")]
    drift = []
    for name in sorted(PROXY_TOOLS):
        entry = TOOL_METADATA.get(name)
        if entry is None:
            drift.append(_finding(name, '', 'schema_internal', 'missing from TOOL_METADATA'))
            continue
        drift.extend(check_schema_internal(name, _build_schema_from_metadata(name, entry)['parameters']))
    return drift


def _render_text(res, args):
    lines = []
    if args.list_skipped:
        lines.append('Skipped:')
        for name in sorted(res['proxy_skipped']):
            lines.append(f"  {name} (proxy, signature-skip)")
        for name in sorted(res.get('skipped', [])):
            lines.append(f"  {name} (skipped)")
        lines.append('  MCP tools: runtime-generated, out of scope')
        lines.append('')
    if res['drift']:
        lines.append('Drift (failures):')
        by_tool = {}
        for f in sorted(res['drift'], key=lambda d: (d['tool'], d['param'], d['kind'])):
            by_tool.setdefault(f['tool'], []).append(f)
        for tool in sorted(by_tool):
            lines.append(f"  {tool}")
            for f in by_tool[tool]:
                lines.append(f"    {f['param'] or '-'}  {f['kind']}  {f['detail']}")
        lines.append('')
    if res['warnings'] and not args.quiet_warnings:
        lines.append('Warnings:')
        by_tool = {}
        for f in sorted(res['warnings'], key=lambda d: (d['tool'], d['param'], d['kind'])):
            by_tool.setdefault(f['tool'], []).append(f)
        for tool in sorted(by_tool):
            lines.append(f"  {tool}")
            for f in by_tool[tool]:
                lines.append(f"    {f['param'] or '-'}  {f['kind']}  {f['detail']}")
        lines.append('')
    status = 'OK' if res['exit'] == 0 else 'FAIL'
    lines.append(f"{status}: {len(res['drift'])} drift, {len(res['warnings'])} warning(s), "
                 f"{res['tools_checked']} tool(s) checked, exit {res['exit']}")
    lines.append('MCP tools out of scope (runtime-generated).')
    return '\n'.join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Check tool schemas vs call() signatures.')
    parser.add_argument('--json', action='store_true', help='machine-readable output')
    parser.add_argument('--strict', action='store_true', help='warnings (and import failures) fail')
    parser.add_argument('--quiet-warnings', action='store_true', help='suppress warnings in human output')
    parser.add_argument('--root', default=None, help='repo root (default: parent of scripts/)')
    parser.add_argument('--list-skipped', action='store_true', help='show proxy + MCP skip list')
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parent.parent
    if not (root / 'agent_cascade' / 'tools').is_dir():
        print(f"error: agent_cascade/tools not found under {root}", file=sys.stderr)
        return 2

    try:
        registry, import_errors = collect_tools(root)
    except Exception as exc:  # noqa: BLE001 - unreadable tree is an exit-2 error
        print(f"error: failed to load tool registry: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    try:
        from agent_cascade.tools.base import BaseTool
    except Exception as exc:  # noqa: BLE001
        print(f"error: failed to import BaseTool: {exc}", file=sys.stderr)
        return 2

    drift, warnings, skipped, tools_checked = [], list(import_errors), [], 0
    for name in sorted(registry):
        if name in SENTINEL_TOOLS or name in PROXY_TOOLS:
            skipped.append(name)
            continue
        cls = registry[name]
        if not (isinstance(cls, type) and issubclass(cls, BaseTool)):
            skipped.append(name)
            continue
        tools_checked += 1
        d, w = check_tool(name, cls)
        drift.extend(d)
        warnings.extend(w)
    drift.extend(_check_proxy_schemas())

    exit_code = 1 if drift else 0
    if args.strict and warnings:
        exit_code = 2 if import_errors else 1

    res = {
        'exit': exit_code,
        'tools_checked': tools_checked,
        'proxy_skipped': sorted(PROXY_TOOLS),
        'skipped': sorted(skipped),
        'mcp_out_of_scope': True,
        'drift': sorted(drift, key=lambda d: (d['tool'], d['param'], d['kind'])),
        'warnings': sorted(warnings, key=lambda d: (d['tool'], d['param'], d['kind'])),
        'count_kinds': dict(Counter(f['kind'] for f in drift + warnings)),
    }
    if args.json:
        print(json.dumps(res, ensure_ascii=True, indent=2, sort_keys=True))
    else:
        print(_render_text(res, args))
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
