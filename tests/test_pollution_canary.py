"""Positive end-to-end canary for the random-order pollution lane.

Unlike tests/test_pollution_fixture.py (autouse teardown after *every*
test, so both tests pass in any order), this pair really leaks: the
polluter appends to a module global with no per-test cleanup, so the
victim fails iff the polluter ran earlier in the same process, and
passes alone / first. The leak is process-local (a module global, not
os.environ / sys.modules / a file).

Safety in the main suite: both tests are marked ``pollution_canary``
(excluded by the shared ``PYTEST_MARKERS`` filter in
.github/workflows/tests.yml) AND gated behind ``POLLUTION_LANE=1``
(skipif). With defaults they are skipped -- never run, never leak.
The lane job sets POLLUTION_LANE=1 and re-includes the marker, so
there the victim produces a real failure in the JUnit XML that the
rerun planner pairs (alone: pass, paired with polluter: fail).

Run serially (-n 0): under xdist workers the leak cannot cross
processes, so both tests would pass silently. The lane runs serially.

Cleanup: the module-scoped autouse fixture below clears the global
after the last test in this module, so a skipped/failed lane run
cannot poison later tests in the same process. Cleanup is
module-scoped, not per-test, on purpose: a per-test teardown would
erase the leak before the victim and destroy the canary signal.
"""

import os

import pytest

_LEAKED_STATE = []


@pytest.fixture(scope='module', autouse=True)
def _clear_leaked_state_after_module():
    yield
    _LEAKED_STATE.clear()


@pytest.mark.pollution_canary
@pytest.mark.skipif(os.environ.get('POLLUTION_LANE') != '1',
                    reason='pollution-lane canary: set POLLUTION_LANE=1 to run')
def test_pollution_canary_polluter_leaks():
    _LEAKED_STATE.append('leaked')
    assert _LEAKED_STATE == ['leaked']


@pytest.mark.pollution_canary
@pytest.mark.skipif(os.environ.get('POLLUTION_LANE') != '1',
                    reason='pollution-lane canary: set POLLUTION_LANE=1 to run')
def test_pollution_canary_victim_requires_clean_state():
    assert _LEAKED_STATE == []
