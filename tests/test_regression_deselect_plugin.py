"""Unit tests for scripts/regression_deselect_plugin.py."""

import importlib.util
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'regression_deselect_plugin.py'
_spec = importlib.util.spec_from_file_location('regression_deselect_plugin', _MODULE_PATH)
assert _spec and _spec.loader
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)


class _Item:
    def __init__(self, nodeid):
        self.nodeid = nodeid


def _items(*nodeids):
    return [_Item(nodeid) for nodeid in nodeids]


def test_filters_matching_nodeids_and_leaves_others(tmp_path, monkeypatch):
    deselect = tmp_path / 'x.deselect.txt'
    deselect.write_text('tests/foo.py::test_a\ntests/foo.py::test_c\n', encoding='utf-8')
    monkeypatch.setenv(plugin.ENV_VAR, str(deselect))
    items = _items('tests/foo.py::test_a', 'tests/foo.py::test_b', 'tests/foo.py::test_c')
    plugin.pytest_collection_modifyitems(None, items)
    assert [item.nodeid for item in items] == ['tests/foo.py::test_b']


def test_unlisted_and_absent_nodeids_are_harmless(tmp_path, monkeypatch):
    deselect = tmp_path / 'x.deselect.txt'
    deselect.write_text('tests/foo.py::test_absent\n\n', encoding='utf-8')
    monkeypatch.setenv(plugin.ENV_VAR, str(deselect))
    items = _items('tests/foo.py::test_a')
    plugin.pytest_collection_modifyitems(None, items)
    assert [item.nodeid for item in items] == ['tests/foo.py::test_a']


def test_unset_env_is_noop(monkeypatch):
    monkeypatch.delenv(plugin.ENV_VAR, raising=False)
    items = _items('tests/foo.py::test_a')
    plugin.pytest_collection_modifyitems(None, items)
    assert [item.nodeid for item in items] == ['tests/foo.py::test_a']


def test_missing_file_is_noop(tmp_path, monkeypatch):
    monkeypatch.setenv(plugin.ENV_VAR, str(tmp_path / 'missing.deselect.txt'))
    items = _items('tests/foo.py::test_a')
    plugin.pytest_collection_modifyitems(None, items)
    assert [item.nodeid for item in items] == ['tests/foo.py::test_a']
