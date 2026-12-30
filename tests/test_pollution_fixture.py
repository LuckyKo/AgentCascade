"""State-leak hygiene fixture for the random-order pollution lane.

Order-independent by construction: the polluter leaks a module global,
the victim asserts it is clean, and an autouse teardown restores it
after every test in this module, so both tests pass in any order.
Detection logic is unit-tested synthetically in
tests/test_pollution_report.py.
"""

import pytest

_LEAKED_STATE = []


@pytest.fixture(autouse=True)
def _restore_leaked_state():
    yield
    _LEAKED_STATE.clear()


def test_polluter_leaks_module_state():
    _LEAKED_STATE.append('leaked')
    assert _LEAKED_STATE == ['leaked']


def test_victim_requires_clean_state():
    assert _LEAKED_STATE == []
