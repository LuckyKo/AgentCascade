"""Unit tests for the shared ``spy_tool_warning`` conftest fixture (BUG_0728).

Covers recording, the no-dedup default, ``emulate_dedup`` mode mirroring the real
exact-string dedup at ``operation_manager/path_security.py:103``, both assertion
helpers (pass + fail paths), teardown restore, and that the patch target is the
path_security HOME module (the binding lazy-importing callers resolve at call time).
"""

import inspect

import pytest
from unittest.mock import MagicMock

import agent_cascade.operation_manager.path_security as _path_security_mod

# Captured at MODULE import time — before any fixture in this file can run, so it is
# the real production function. ``test_restores_after_fixture`` compares against it.
_REAL_FN = _path_security_mod._queue_tool_warning


def test_records_call_args(spy_tool_warning):
    spy_tool_warning(MagicMock(), 'inst-a', 'warn-1')
    assert spy_tool_warning.warning_texts == ['warn-1']
    assert spy_tool_warning.targets == ['inst-a']
    assert spy_tool_warning.call_count == 1


def test_no_dedup_by_default(spy_tool_warning):
    """Default is pure recording: identical calls both recorded, nothing lands in
    ._queued (the landing list is dedup-emulation only), return is return_value (True)."""
    assert spy_tool_warning(MagicMock(), 'a', 'x') is True
    assert spy_tool_warning(MagicMock(), 'a', 'x') is True
    assert spy_tool_warning.call_count == 2
    assert spy_tool_warning.warning_texts == ['x', 'x']
    assert spy_tool_warning._queued == []


def test_dedup_emulation_collapses_exact(spy_tool_warning):
    spy_tool_warning.emulate_dedup = True
    assert spy_tool_warning(MagicMock(), 'a', 'x') is True
    assert spy_tool_warning(MagicMock(), 'a', 'x') is False  # exact-dup collapsed
    assert spy_tool_warning(MagicMock(), 'a', 'y') is True
    assert spy_tool_warning._queued == ['x', 'y']
    assert spy_tool_warning.call_count == 3  # every call still recorded


def test_payloads_distinct_helper_pass(spy_tool_warning):
    for i, text in enumerate(['a', 'b', 'c']):
        spy_tool_warning(MagicMock(), f'inst-{i}', text)
    spy_tool_warning.assert_payloads_distinct(expected=3)


def test_payloads_distinct_helper_fail(spy_tool_warning):
    spy_tool_warning(MagicMock(), 'a', 'dup')
    spy_tool_warning(MagicMock(), 'a', 'dup')  # duplicate -> would collapse under real dedup
    with pytest.raises(AssertionError):
        spy_tool_warning.assert_payloads_distinct()


def test_dedup_collapsed_helper(spy_tool_warning):
    spy_tool_warning.emulate_dedup = True
    spy_tool_warning(MagicMock(), 'a', 'x')
    spy_tool_warning(MagicMock(), 'a', 'x')  # collapsed -> only one in ._queued
    spy_tool_warning.assert_dedup_collapsed('x')  # >=2 recorded, exactly 1 landed

    # A single emission has nothing collapsed -> the >=2 precondition must fail.
    fresh = spy_tool_warning  # same spy; assert against a text emitted once
    spy_tool_warning(MagicMock(), 'a', 'solo')
    with pytest.raises(AssertionError):
        spy_tool_warning.assert_dedup_collapsed('solo')


def test_restores_after_fixture():
    """No fixture requested here, so monkeypatch has torn down: the real function is back."""
    assert _path_security_mod._queue_tool_warning is _REAL_FN
    assert inspect.isfunction(_path_security_mod._queue_tool_warning)


def test_patch_target_is_home_module(spy_tool_warning):
    """A lazy-importing, production-style caller must resolve the patched home-module attr."""
    def caller(pool, name, text):
        from agent_cascade.operation_manager.path_security import _queue_tool_warning
        return _queue_tool_warning(pool, name, text)

    assert caller(MagicMock(), 'inst-z', 'hello') is True
    assert spy_tool_warning.warning_texts == ['hello']
    assert spy_tool_warning.targets == ['inst-z']
