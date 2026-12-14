"""BUG_0573 B: list_dir schema/implementation reconciliation (option 3).

``ListDir.call()`` used to read seven keys its model-facing schema never declared
(``exclude``, ``min_size``, ``max_size``, ``modified_after``, ``modified_before``,
``show_summary``, ``skip_vcs``). Because the schema is ``additionalProperties: false``
and ``call()`` runs ``_verify_json_format_args``, any model call carrying those
keys was hard-rejected even though the implementation supported them.

Resolution: expose ``show_summary`` and ``modified_after`` (the two worth surfacing);
delete the five other undeclared reads and their keyword passthroughs, letting
``OperationManager.list_directory``'s own defaults (``exclude=None``,
``skip_vcs=True``, ``min_size/max_size/modified_before=None``) apply.

Regression guards:
- the two newly-declared params no longer trip the schema (they reach the operation
  manager, threaded correctly);
- a now-dropped param (``min_size``) is still rejected by ``additionalProperties`` —
  the closure did not silently reopen the surface.
"""

import json
from types import SimpleNamespace

from agent_cascade.tools.custom.file_ops import ListDir


def _fake_pool(captured):
    """A pool whose list_directory records kwargs and returns a sentinel."""
    def fake_list_directory(*args, **kwargs):
        captured.update(kwargs)
        return 'listing'

    return SimpleNamespace(operation_manager=SimpleNamespace(list_directory=fake_list_directory))


def test_show_summary_is_accepted_and_threaded():
    captured = {}
    tool = ListDir(agent_pool=_fake_pool(captured))

    result = tool.call(json.dumps({'path': '.', 'show_summary': True}))

    assert 'unknown parameter' not in str(result), f'show_summary still treated as unknown: {result!r}'
    assert result == 'listing'
    assert captured.get('show_summary') is True, captured


def test_modified_after_is_accepted_and_threaded():
    captured = {}
    tool = ListDir(agent_pool=_fake_pool(captured))

    result = tool.call(json.dumps({'path': '.', 'modified_after': '2026-01-15'}))

    assert 'unknown parameter' not in str(result), f'modified_after still treated as unknown: {result!r}'
    assert result == 'listing'
    assert captured.get('modified_after') == '2026-01-15', captured


def test_dropped_size_param_is_still_rejected():
    """min_size was an undeclared read; it stays rejected (surface remains closed)."""
    captured = {}
    tool = ListDir(agent_pool=_fake_pool(captured))

    result = tool.call(json.dumps({'path': '.', 'min_size': '1KB'}))

    assert str(result).startswith('ERROR'), f'min_size should be rejected, got {result!r}'
    assert 'unknown parameter(s)' in str(result) and 'min_size' in str(result), result
    assert captured == {}, f'operation manager must not be reached on schema failure: {captured}'
