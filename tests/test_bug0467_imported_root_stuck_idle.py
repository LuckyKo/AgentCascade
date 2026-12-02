"""BUG_0467 — imported-log root stuck IDLE after ``continue``.

Root cause (see PLAN_BUG_0467.md): after ``load_session_from_log`` (import/restart) a
prior termination can leave the root's NAME in ``pool.terminated_instances`` while the
freshly installed instance object is clean (``state=IDLE``, ``is_terminated=False``).
``is_instance_terminated``'s ``in_set`` term (pool/slots.py:464) then reports True ->
``_is_terminal_stop`` short-circuits ``continue`` with no LLM call, leaving the root
stuck IDLE.

The fix (pool/session_io.py, after the ``_state_lock`` block, under ``_pool_lock``
alone) discards ``instance_name`` from ``terminated_instances``.

Harness: reuses the proven ``_PoolDouble(SessionIOMixin)`` that drives the REAL
``load_session_from_log`` (tests/test_session_restore_pool_ref.py) rather than rebuilding
one. ``get_instance`` / ``is_instance_terminated`` are added on the double to mirror the
real production predicates — ``is_instance_terminated`` replicates the exact
``in_set OR inst.is_terminated`` term the engine reads, so the RED/GREEN proof exercises
the very predicate the bug fires on. They live on the harness, NOT in production.
"""

import json
from types import SimpleNamespace

import pytest

from agent_cascade.agent_instance import AgentState
# Reuse the proven load_session_from_log double + its no-op logger stand-in.
from tests.test_session_restore_pool_ref import _FakeInstanceLogger, _PoolDouble

NAME = 'X'
OTHER = 'OTHER'


class _BugPoolDouble(_PoolDouble):
    """``_PoolDouble`` + the two pool-surface methods the assertions drive.

    ``is_instance_terminated`` replicates pool/slots.py:464 exactly:
    ``in_set OR inst.is_terminated``. That ``in_set`` term is what makes a clean
    fresh instance report terminated when only its NAME lingers in the set.
    """

    def get_instance(self, name):
        return self.instances.get(str(name).strip())

    def is_instance_terminated(self, name):
        inst = self.get_instance(name)
        in_set = name in self.terminated_instances
        inst_flag = getattr(inst, 'is_terminated', False) if inst is not None else False
        return bool(in_set or inst_flag)


def _log_text(name):
    """Minimal JSONL: metadata wrapper + system + one user + one assistant message."""
    return '\n'.join([
        json.dumps({'metadata': {'instance_name': name, 'agent_class': 'Orchestrator'}}),
        json.dumps({'role': 'system', 'content': 'You are a test orchestrator.'}),
        json.dumps({'role': 'user', 'content': 'Do the thing.'}),
        json.dumps({'role': 'assistant', 'content': 'Done.'}),
    ])


@pytest.fixture(autouse=True)
def _no_real_instance_logger(monkeypatch):
    """Keep the harness's post-load logger setup from writing real files (mirrors the
    reference module's fixture, which does not auto-apply across test modules)."""
    import agent_cascade.logger.agent_instance_logger as ail
    monkeypatch.setattr(ail, 'AgentInstanceLogger', _FakeInstanceLogger)


class TestBug0467ImportedRootStuckIdle:

    def test_orphaned_membership_is_the_bug_trigger(self):
        """RED-control (non-vacuity): the seed ALONE makes is_instance_terminated True.

        A clean instance object (``is_terminated=False``, ``state=IDLE``) still reports
        terminated purely via the ``in_set`` term. This is the exact condition that
        makes ``_is_terminal_stop`` short-circuit with no LLM call, and it is what stays
        True on unfixed code — so it must be cleared by the load.
        """
        pool = _BugPoolDouble()
        pool.terminated_instances.add(NAME)
        # Fresh (re)loaded object is clean, yet the NAME lingers in the pool set.
        pool.instances[NAME] = SimpleNamespace(
            instance_name=NAME, is_terminated=False, state=AgentState.IDLE)
        assert pool.instances[NAME].is_terminated is False
        assert pool.instances[NAME].state == AgentState.IDLE
        assert pool.is_instance_terminated(NAME) is True  # in_set term fires -> the bug

    def test_loaded_root_membership_cleared_after_import(self):
        """THE FIX (GREEN): load discards the loaded root's name, reviving it.

        FAILS on unfixed code (membership survives -> is_instance_terminated True).
        """
        pool = _BugPoolDouble()
        pool.terminated_instances.add(NAME)
        status = pool.load_session_from_log(
            _log_text(NAME), target_instance=NAME, clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"
        # BUG_0467: the orphaned membership is gone.
        assert NAME not in pool.terminated_instances
        inst = pool.get_instance(NAME)
        assert inst is not None, 'load_session_from_log did not install the loaded root'
        assert inst.state == AgentState.IDLE
        assert pool.is_instance_terminated(NAME) is False

    def test_discard_scoped_to_loaded_root_only(self):
        """Guard-inertness: a DIFFERENT terminated name must SURVIVE the load.

        The discard is scoped to ``instance_name`` only; the 'terminated root stays
        dead' contract must not be weakened for other names.
        """
        pool = _BugPoolDouble()
        pool.terminated_instances.add(NAME)
        pool.terminated_instances.add(OTHER)
        status = pool.load_session_from_log(
            _log_text(NAME), target_instance=NAME, clear_sub_agents_before_load=False)
        assert not str(status).startswith('Error'), f"session load failed: {status}"
        assert NAME not in pool.terminated_instances
        assert OTHER in pool.terminated_instances
        assert pool.is_instance_terminated(OTHER) is True
