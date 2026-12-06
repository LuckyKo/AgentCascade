"""BUG_0471 regression suite: seamless park/restore for a swap-broken call_agent chain.

The live repro: a sync-nested ``call_agent`` parent whose child is swap-broken mid-run
(stamped ``_park_state_before`` at the barrier — the ONE durable "was live at the
barrier" trace per BUG_0483 §10 — and popped off ``active_stack``) parks while the child
still runs. The new contract:

  (a) the blocked parent is preserved (never IDLE-collapsed) across park/restore and ends
      RUNNING after its delivered answer is consumed;
  (b) NO synthetic killed/orphan FUNCTION is appended to the parent's open ``call_agent``
      at park or restore;
  (c) the child's REAL answer is delivered into the parent's open ``call_agent`` on
      restore and the parent continues with it — the child is continued once, never
      re-run from scratch.

Flag-OFF stays byte-identical: no edge relaxation, no delivery, no kicks.

Fleet helpers are reused from tests/test_job_e2e_nested.py (same park/restore machinery,
single source of truth for the fleet shapes). Fleet instance doubles only carry a
``conversation`` after restore (pre-run they are bare doubles), so pre-run state is
asserted via agent state and the persisted JSONL log, never via ``.conversation``.
"""

import pytest

from agent_cascade import job_driver
from agent_cascade.agent_instance import AgentState
from agent_cascade.llm.schema import FUNCTION

from tests.test_job_e2e_nested import (
    KILLED_RESULT_MARK,
    LEAF,
    MAIN,
    OPEN_PARENT_FID,
    PENDING_ARGS,
    PENDING_FID,
    PENDING_TOOL,
    QUICK_JOB,
    REAL_LEAF_ANSWER,
    _install_recording_dispatcher,
    _midtool_fleet,
    _stub_midtool_seams,
    _swap_interrupt_fleet,
)
from tests._snapshot_fleet_double import _settle_resume_drivers


@pytest.fixture(autouse=True)
def _swap_env(monkeypatch):
    """Zero the park grace window so the park sweep runs immediately inside run_job.
    The ENABLE/SUSPEND flags are set explicitly in each test body (mirroring the e2e
    suite's style) so every test pins its own flag environment."""
    monkeypatch.setattr('agent_cascade.settings.SNAPSHOT_GRACE_SECONDS', 0)


def _call_agent_results(inst):
    """The call_agent FUNCTION results present in an instance's conversation
    (``FUNCTION`` is the lowercase schema constant, schema.py:29)."""
    return [m for m in inst.conversation
            if (m.get('role') if isinstance(m, dict) else m.role) == FUNCTION
            and (m.get('name') if isinstance(m, dict) else m.name) == 'call_agent']


def _all_texts(inst):
    return [m.get('content') if isinstance(m, dict) else m.content
            for m in inst.conversation]


def test_swap_park_restore_delivers_leaf_answer_to_parent(tmp_path, monkeypatch):
    """THE live repro (answered-boundary leaf): park fired while the swap-broken child
    runs; on restore the leaf is continued once and its real answer is delivered into
    the parent's open call_agent, which then continues to RUNNING."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True)
    pool = _swap_interrupt_fleet(tmp_path, parent_state=AgentState.RUNNING)
    recorded = {}
    _stub_midtool_seams(monkeypatch, pool, tmp_path, recorded)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'ok', result
    _settle_resume_drivers()

    main_inst = pool.instances[MAIN]
    # (a) parent preserved across restore and continued to RUNNING — never IDLE-stranded.
    assert main_inst.state == AgentState.RUNNING, \
        f'MAIN ended {main_inst.state}, expected RUNNING (continued past its call)'
    # (b) no synthetic killed/orphan close anywhere in the chain.
    for name in (MAIN, LEAF):
        assert not any(KILLED_RESULT_MARK in (t or '') for t in _all_texts(pool.instances[name])), \
            f'{name} got a killed-tool-result placeholder'
    # (c) the child's real answer is delivered exactly once, under the open call's id.
    delivered = _call_agent_results(main_inst)
    assert len(delivered) == 1, \
        f'MAIN expected exactly one delivered call_agent result; got {len(delivered)}'
    extra = delivered[0].get('extra') if isinstance(delivered[0], dict) else delivered[0].extra
    content = delivered[0].get('content') if isinstance(delivered[0], dict) else delivered[0].content
    assert extra.get('function_id') == OPEN_PARENT_FID, f'wrong function_id; extra={extra}'
    assert content == REAL_LEAF_ANSWER, f'delivered {content!r}, expected the leaf REAL answer'
    # The child was continued exactly once (kicked), before its delivered parent — it is
    # never re-run from scratch (no second leaf kick).
    kicked = recorded.get('kicked', [])
    assert kicked.count(LEAF) == 1, f'leaf kicked more than once (re-run?); kicked={kicked}'
    assert LEAF in kicked and MAIN in kicked and kicked.index(LEAF) < kicked.index(MAIN), \
        f'expected leaf kicked first, then the delivered parent; kicked={kicked}'


def test_open_shell_cmd_leaf_delivered_on_restore(tmp_path, monkeypatch):
    """Variant with an OPEN (unanswered) shell_cmd tool call on the leaf: the park
    suspends and preserves the pending call (no killed-close), restore re-dispatches it
    with its exact args, and the leaf's continuation answer is delivered to the parent."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True)
    pool = _midtool_fleet(tmp_path)
    # Retarget the leaf's open pending tool from run_command to shell_cmd (in memory AND
    # in the persisted JSONL — restore rebuilds the conversation from the log). The fleet
    # mints the leaf log as 'leaf.jsonl'.
    leaf = pool.instances[LEAF]
    renamed = 0
    for m in leaf.conversation:
        fc = (m.get('function_call') if isinstance(m, dict)
              else getattr(m, 'function_call', None))
        if fc is not None and (fc.get('name') if isinstance(fc, dict)
                               else getattr(fc, 'name', None)) == PENDING_TOOL:
            if isinstance(fc, dict):
                fc['name'] = 'shell_cmd'
            else:
                fc.name = 'shell_cmd'
            renamed += 1
    assert renamed == 1, f'expected one open {PENDING_TOOL} call on the leaf; renamed {renamed}'
    log = tmp_path / 'leaf.jsonl'
    log.write_text(
        log.read_text(encoding='utf-8').replace(f'"{PENDING_TOOL}"', '"shell_cmd"'),
        encoding='utf-8')

    recorded = {}
    _stub_midtool_seams(monkeypatch, pool, tmp_path, recorded)
    calls = []
    _install_recording_dispatcher(pool, calls)

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'ok', result
    _settle_resume_drivers()

    # The pending shell_cmd was re-dispatched once, with its exact recorded args —
    # suspended, NOT killed-closed at park.
    assert calls == [
        {'instance_name': LEAF, 'name': 'shell_cmd',
         'arguments': PENDING_ARGS, 'function_id': PENDING_FID},
    ], f'pending shell_cmd not re-dispatched with exact args; calls={calls}'
    leaf_texts = _all_texts(leaf)
    assert not any(KILLED_RESULT_MARK in (t or '') for t in leaf_texts), \
        f'leaf open shell_cmd was killed-closed at park; texts={leaf_texts}'
    # The continuation answer is delivered into the parent's open call_agent.
    delivered = _call_agent_results(pool.instances[MAIN])
    assert len(delivered) == 1, \
        f'MAIN expected exactly one delivered call_agent result; got {len(delivered)}'
    extra = delivered[0].get('extra') if isinstance(delivered[0], dict) else delivered[0].extra
    content = delivered[0].get('content') if isinstance(delivered[0], dict) else delivered[0].content
    assert extra.get('function_id') == OPEN_PARENT_FID and content == REAL_LEAF_ANSWER, \
        f'MAIN delivery mismatch; extra={extra}, content={content!r}'
    assert pool.instances[MAIN].state == AgentState.RUNNING, \
        f'MAIN ended {pool.instances[MAIN].state}, expected RUNNING'


def test_flag_off_is_byte_identical(tmp_path, monkeypatch):
    """Flag-OFF contract: no edge relaxation, no delivery, no kicks — run_job skips and
    the fleet (agent state + persisted log) is untouched."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    monkeypatch.setattr('agent_cascade.settings.SUSPEND_NESTED_CHAIN_ON_PARK', True)
    pool = _swap_interrupt_fleet(tmp_path, parent_state=AgentState.RUNNING)
    recorded = {}
    _stub_midtool_seams(monkeypatch, pool, tmp_path, recorded)

    pre_state = pool.instances[MAIN].state
    main_log = tmp_path / 'main.jsonl'
    pre_bytes = main_log.read_bytes()

    result = job_driver.run_job(pool, dict(QUICK_JOB), 'hello')
    assert result['status'] == 'skipped', result

    assert pool.instances[MAIN].state == pre_state, 'MAIN state changed with flag off'
    assert main_log.read_bytes() == pre_bytes, 'main.jsonl mutated with flag off'
    assert recorded.get('kicked', []) == [], f'instances driven with flag off; kicked={recorded}'
