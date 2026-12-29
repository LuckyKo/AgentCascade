#!/usr/bin/env python3
"""Read-only census of the model-facing tool surface (BUG_0758).

The drift checker ``check_api_drift.py`` answers a pass/fail question.  A
reviewer instead needs the *answer*: how many tools are registered, which are
pure envelope vs envelope-with-named-extras vs named, and each schema's shape
(``required`` subset of ``properties``, ``additionalProperties`` presence),
with the import set that produced the registry printed alongside so the count
is reproducible rather than hand-rolled.

Read-only: tools are never instantiated.  Enumeration and schema
normalization are reused from ``check_api_drift`` (single source of truth for
the module walk's skip rules and the dict-vs-legacy-list schema handling).
This module only adds the per-tool ``call()`` signature rendering and the
aggregate summary.

Modes for a registry entry:

* ENVELOPE -- ``call(self, params, ...)``: the model's argument dict arrives as
  ``params``; named params after it are extras (runtime injections or named
  sugar).  A tool with no named extras is a *pure envelope*.
* NAMED -- first param is not a positional ``params``.
* proxy / sentinel / non-tool -- the skipped classes (no real ``call()`` or
  runtime-generated), reported as skipped rather than checked.

Exit codes: 0 on a successful census regardless of schema anomalies (anomalies
are flags, not failures), 2 on usage/IO error (e.g. ``agent_cascade/tools``
missing under ``--root``, registry import failure).
"""

import argparse
import inspect
import json
import sys
from pathlib import Path

# Reuse the drift checker for enumeration and schema normalization.  When run
# as ``python scripts/tool_census.py`` the script dir is the first sys.path
# entry, but make that explicit so an arbitrary cwd works the same way.
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
import check_api_drift as drift  # noqa: E402  (after sys.path insert)

POSITIONAL_KINDS = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.POSITIONAL_ONLY)
ALL_NAMED_KINDS = (
    inspect.Parameter.POSITIONAL_OR_KEYWORD,
    inspect.Parameter.POSITIONAL_ONLY,
    inspect.Parameter.KEYWORD_ONLY,
)


def classify_skip(name, cls):
    """Return 'proxy'/'sentinel'/'non-tool' for a skipped entry, else ``None``.

    Kept separate from ``census_tool`` so classification is unit-testable
    without a registered ``BaseTool``: proxy and sentinel are matched by name,
    everything without an inspectable ``call()`` is 'non-tool'.
    """
    if name in drift.PROXY_TOOLS:
        return 'proxy'
    if name in drift.SENTINEL_TOOLS:
        return 'sentinel'
    if not (isinstance(cls, type) and callable(getattr(cls, 'call', None))):
        return 'non-tool'
    return None


def _render_shape(params):
    """Render a param list (after ``self``) as ``name`` / ``name=default`` /
    ``*args`` / ``**kwargs`` strings."""
    rendered = []
    for p in params:
        if p.kind is inspect.Parameter.VAR_KEYWORD:
            rendered.append(f'**{p.name}')
        elif p.kind is inspect.Parameter.VAR_POSITIONAL:
            rendered.append(f'*{p.name}')
        elif p.default is inspect.Parameter.empty:
            rendered.append(p.name)
        else:
            rendered.append(f'{p.name}=default')
    return rendered


def _schema_record(cls):
    """Schema shape from ``cls.parameters`` via the shared normalizer.

    ``required_subset_of_properties`` compares the normalized ``required`` list
    against the normalized ``properties`` (so the legacy list-of-{name,
    required} form is handled the same as the dict form).
    """
    parameters = getattr(cls, 'parameters', None)
    if isinstance(parameters, dict):
        form = 'dict'
    elif isinstance(parameters, list):
        form = 'list'
    else:
        form = 'missing'
    props, required, _errors = drift._normalize_schema(parameters)
    present = isinstance(parameters, dict) and 'additionalProperties' in parameters
    return {
        'parameters_form': form,
        'properties_count': len(props),
        'required': required,
        'required_subset_of_properties': all(r in props for r in required),
        'additional_properties_present': present,
        'additional_properties': parameters.get('additionalProperties') if present else None,
    }


def _non_tool_record(name, cls):
    """Census record for a non-tool entry: no inspectable signature, so the
    signature fields are empty and only the schema shape is reported."""
    return {'name': name, 'mode': 'non-tool', 'signature_shape': [], 'named_extras': 0,
            'has_var_kwargs': False, 'schema': _schema_record(cls)}


def census_tool(name, cls):
    """Return a read-only census record for one registry entry.

    Never instantiates ``cls``; reads ``cls.parameters`` and
    ``inspect.signature(cls.call)`` only, exactly like ``check_api_drift``.
    """
    skip = classify_skip(name, cls)
    if skip == 'non-tool':
        return _non_tool_record(name, cls)
    if skip:  # proxy / sentinel -- report the skip mode verbatim
        return {'name': name, 'mode': skip, 'signature_shape': [], 'named_extras': 0,
                'has_var_kwargs': False, 'schema': _schema_record(cls)}

    try:
        sig = inspect.signature(cls.call)
    except (TypeError, ValueError):
        return _non_tool_record(name, cls)

    params = list(sig.parameters.values())
    if params and params[0].name == 'self':
        params = params[1:]
    if not params:
        return _non_tool_record(name, cls)

    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    is_envelope = params[0].name == 'params' and params[0].kind in POSITIONAL_KINDS
    if is_envelope:
        extras = [p for p in params[1:] if p.kind in ALL_NAMED_KINDS]
    else:
        extras = [p for p in params if p.kind in ALL_NAMED_KINDS]
    return {
        'name': name,
        'mode': 'envelope' if is_envelope else 'named',
        'signature_shape': _render_shape(params),
        'named_extras': len(extras),
        'has_var_kwargs': has_var_kw,
        'schema': _schema_record(cls),
    }


def _flags(rec):
    """Anomaly flags for a checked record (never for skipped entries)."""
    flags = []
    schema = rec['schema']
    if not schema['required_subset_of_properties']:
        flags.append('NOT_SUBSET')
    if rec['mode'] == 'envelope' and not rec['has_var_kwargs']:
        flags.append('NO_VAR_KWARGS')
    return flags


def _summarize(records):
    """Aggregate the census records into the summary counts."""
    summary = {
        'registered': len(records),
        'checked': 0,
        'proxy_skipped': 0,
        'skipped': [],
        'envelope': 0,
        'named': 0,
        'pure_envelope': 0,
        'envelope_with_extras': 0,
        'required_not_subset': 0,
    }
    for rec in records:
        mode = rec['mode']
        if mode == 'proxy':
            summary['proxy_skipped'] += 1
        elif mode in ('sentinel', 'non-tool'):
            summary['skipped'].append(rec['name'])
        else:
            summary['checked'] += 1
            if mode == 'envelope':
                summary['envelope'] += 1
                if rec['named_extras'] == 0:
                    summary['pure_envelope'] += 1
                else:
                    summary['envelope_with_extras'] += 1
            else:
                summary['named'] += 1
            if not rec['schema']['required_subset_of_properties']:
                summary['required_not_subset'] += 1
    return summary


def _render_text(records, summary, import_modules, import_errors):
    lines = []
    for rec in sorted(records, key=lambda r: r['name']):
        flags = _flags(rec)
        line = (f"  {rec['name']}  {rec['mode']}  {' '.join(rec['signature_shape'])}  "
                f"props={rec['schema']['properties_count']} "
                f"required={len(rec['schema']['required'])}")
        if flags:
            line += '  ' + ' '.join(flags)
        lines.append(line)
    lines.append('')
    lines.append(f"registered={summary['registered']} checked={summary['checked']} "
                 f"proxy_skipped={summary['proxy_skipped']} skipped={len(summary['skipped'])}")
    lines.append(f"envelope={summary['envelope']} pure_envelope={summary['pure_envelope']} "
                 f"envelope_with_extras={summary['envelope_with_extras']} named={summary['named']}")
    lines.append(f"required_not_subset={summary['required_not_subset']}")
    if summary['skipped']:
        lines.append('skipped: ' + ', '.join(sorted(summary['skipped'])))
    lines.extend(_import_lines(import_modules, import_errors))
    return '\n'.join(lines)


def _import_lines(import_modules, import_errors):
    lines = [f"import_modules={len(import_modules)}"]
    lines.extend(f"  {mod}" for mod in import_modules)
    if import_errors:
        lines.append(f"import_errors={len(import_errors)}")
        lines.extend(f"  {err['tool']}: {err['detail']}" for err in import_errors)
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Read-only census of the tool surface.')
    parser.add_argument('--json', action='store_true', help='machine-readable output')
    parser.add_argument('--root', default=None, help='repo root (default: parent of scripts/)')
    parser.add_argument('--list-imports', action='store_true',
                        help='also echo the imported module list to stderr (human text already lists it)')
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else _SCRIPT_DIR.parent
    if not (root / 'agent_cascade' / 'tools').is_dir():
        print(f"error: agent_cascade/tools not found under {root}", file=sys.stderr)
        return 2

    try:
        registry, import_errors, import_modules = drift.collect_tools(root)
    except Exception as exc:  # noqa: BLE001 - unreadable tree is an exit-2 error
        print(f"error: failed to load tool registry: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    records = [census_tool(name, cls) for name, cls in sorted(registry.items())]
    summary = _summarize(records)

    if args.json:
        payload = {'summary': summary, 'import_modules': import_modules,
                   'import_errors': import_errors, 'records': records}
        print(json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True))
    else:
        print(_render_text(records, summary, import_modules, import_errors))

    # Human text always lists the imports above; --list-imports additionally
    # echoes them to stderr so they are visible even alongside --json (whose
    # stdout is pure JSON), without corrupting stdout.
    if args.list_imports:
        print('\n'.join(_import_lines(import_modules, import_errors)), file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
