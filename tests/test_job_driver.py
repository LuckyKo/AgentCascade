"""Tests for the event-job swap driver (BUG_0377 Commit 2).

Two layers:

  * ``run_job`` orchestration — driven against pool/snapshot/runner doubles to pin the
    swap-back contract: park main -> mint+register -> clear latch -> run -> harvest,
    and (critically) that main is ALWAYS re-activated with gate_checked=True even
    when the run raises. Also: a None park skips without touching the pool.
  * A runtime smoke test for ``execute_agent_turn``, the kick primitive this driver is
    built on. It has zero other production callers, so the mock-only suite above would
    prove nothing about whether a real turn actually runs to exhaustion and lands an
    assistant message. This test drives the REAL generator to completion against a
    stubbed LLM seam (no HTTP) and asserts the turn finalizes to IDLE.

Run: pytest tests/test_job_driver.py -v
"""

import threading
from types import SimpleNamespace

import pytest

from agent_cascade import job_driver
from agent_cascade.engine.core import ExecutionEngine
from agent_cascade.llm.schema import ASSISTANT, SYSTEM, Message


class FakeInstance:
    def __init__(self, name, conversation=None):
        self.instance_name = name
        self.conversation = conversation if conversation is not None else []
        self._compression_lock = threading.Lock()


class FakePool:
    """Minimal pool double: get_instance + the two attrs run_job touches."""

    def __init__(self):
        self.instances = {}
        self.stopped = False
        self._pending_swap_event = threading.Event()

    def get_instance(self, name):
        return self.instances.get(name)


JOB = {'job_id': 'quick', 'system_prompt': 'You answer quickly.',
       'prompt_template': '{payload}', 'max_turns': 8}

MAIN_ENV = object()  # opaque snapshot envelope stand-in


@pytest.fixture
def calls(monkeypatch):
    """Patch every snapshot / runner seam run_job reaches; return a recorder."""
    rec = {'park': [], 'register': [], 'activate': [], 'create': [], 'run': []}

    def park(pool, *, trigger='swap', stack_id=None, **kw):
        rec['park'].append(trigger)
        return MAIN_ENV if len(rec['park']) == 1 else None  # first parks main, second parks job

    def activate(pool, envelope, *, gate_checked=False, normalize_states=False,
                 resume_on_activate=False):
        rec['activate'].append((envelope, gate_checked, normalize_states,
                                resume_on_activate))

    def create(pool, instance_name, system_message_content, max_turns=None, agent_class=None):
        rec['create'].append((instance_name, system_message_content, max_turns, agent_class))
        inst = FakeInstance(instance_name)
        inst.agent_class = agent_class
        pool.instances[instance_name] = inst
        return inst

    def run(pool, name, prompt, ui_cfg):
        rec['run'].append((name, prompt, ui_cfg))
        return iter([])  # execute_agent_turn is a generator; exhaustion = done

    monkeypatch.setattr(job_driver.snapshot, 'park_active_stack', park)
    monkeypatch.setattr(job_driver.snapshot, 'activate_stack', activate)
    monkeypatch.setattr(job_driver.snapshot, 'register_active_stack',
                        lambda sid: rec['register'].append(sid))
    import agent_cascade.api_integration as ai
    import agent_cascade.api_integration_pkg.runner as runner_mod
    monkeypatch.setattr(ai, 'create_main_agent_instance', create)
    monkeypatch.setattr(runner_mod, 'execute_agent_turn', run)
    return rec


def test_run_job_happy_path_parks_runs_and_restores_main(monkeypatch, calls):
    """Main parked -> job runs -> main re-activated with gate_checked=True."""
    pool = FakePool()
    pool.stopped = True  # driver clears it for the run window, then restores it
    pool._pending_swap_event.set()  # park would have latched; driver must clear it
    stopped_during = []

    # Seed an assistant answer so harvest has something to read; also record that the
    # driver cleared pool.stopped for the run (a stopped pool short-circuits the turn).
    def run_with_answer(pool, name, prompt, ui_cfg):
        calls['run'].append((name, prompt, ui_cfg))
        stopped_during.append(pool.stopped)
        pool.instances[name].conversation.append(Message(role=ASSISTANT, content='final answer'))
        return iter([])

    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn', run_with_answer)

    result = job_driver.run_job(pool, JOB, 'hello', ui_cfg={'temperature': 0.7})

    assert result == {'status': 'ok', 'job_id': 'quick', 'output': 'final answer'}
    # main park (trigger='job') + job park in finally
    assert calls['park'] == ['job', 'job']
    # job instance registered
    assert len(calls['register']) == 1
    # run received the rendered prompt + ui_cfg
    assert calls['run'] and calls['run'][0][1] == 'hello' and calls['run'][0][2] == {'temperature': 0.7}
    # main restored, gate_checked=True, with the exact main envelope
    assert calls['activate'] == [(MAIN_ENV, True, True, True)]
    # latch cleared; pool un-stopped for the run window and restored to its prior state
    assert not pool._pending_swap_event.is_set()
    assert stopped_during == [False]   # driver cleared it so the headless turn could run
    assert pool.stopped is True        # M3: restored to the prior (stopped) state


def test_run_job_ws_wired_suppresses_resume_driver(calls, monkeypatch):
    """Scoping decision pin: with WS streaming wired (send_queue + loop), the swap-back
    activation must compute ``resume_on_activate=False`` — on_complete launches the
    streaming resume thread there, and the freeze re-drive driver firing at activation
    would double-drive the resumed chain. Headless jobs (the tests above) compute True."""
    pool = FakePool()
    pool.enqueue_message = lambda *a, **k: None  # inert WS-queue stand-in
    wired = SimpleNamespace()                    # inert send_queue/loop stand-ins

    unified_calls = []

    def unified(**kwargs):
        unified_calls.append(kwargs.get('instance_name'))
        return iter([])

    monkeypatch.setattr('agent_cascade.run_agent_unified.run_agent_thread_unified', unified)

    result = job_driver.run_job(pool, dict(JOB), 'hi', send_queue=wired, loop=wired)

    assert result['status'] == 'ok'
    # The job's turn went through the WS streaming seam, not the headless runner.
    assert calls['run'] == []
    assert unified_calls == [calls['create'][0][0]]
    # The swap-back activation suppressed the re-drive driver.
    assert len(calls['activate']) == 1
    assert calls['activate'][0] == (MAIN_ENV, True, True, False)


def test_run_job_restores_stopped_flag_after_job(calls):
    """M3: a pool stopped before the job is restored to stopped afterwards.

    run_job clears pool.stopped only for the run window; whatever it was before must
    be what it is after, or a resumed main session silently runs un-stopped.
    """
    pool = FakePool()
    pool.stopped = True
    assert job_driver.run_job(pool, dict(JOB), 'hi')['status'] == 'ok'
    assert pool.stopped is True


def test_run_job_leaves_unstopped_pool_untouched(calls):
    """M3: a pool that was not stopped before the job stays not-stopped afterwards."""
    pool = FakePool()
    assert job_driver.run_job(pool, dict(JOB), 'hi')['status'] == 'ok'
    assert pool.stopped is False


def test_run_job_restores_stopped_flag_when_run_raises(monkeypatch, calls):
    """M3: the stopped flag is restored in the finally even when the run raises."""
    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn',
        lambda pool, name, prompt, ui_cfg: (_ for _ in ()).throw(RuntimeError('boom')))

    pool = FakePool()
    pool.stopped = True
    result = job_driver.run_job(pool, dict(JOB), 'hi')

    assert result['status'] == 'error'
    assert pool.stopped is True  # restored despite the exception


def test_run_job_restores_main_when_run_raises(monkeypatch, calls):
    """Symmetry: a run that raises must still restore main in the finally."""
    def boom(pool, name, prompt, ui_cfg):
        raise RuntimeError('engine blew up')

    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn', boom)

    result = job_driver.run_job(FakePool(), JOB, 'hi')

    assert result['status'] == 'error' and result['job_id'] == 'quick'
    # main still restored with gate_checked=True despite the exception
    assert calls['activate'] == [(MAIN_ENV, True, True, True)]
    assert calls['park'] == ['job', 'job']


def test_run_job_mint_failure_skips_run_but_restores_main(monkeypatch, calls):
    """create_main_agent_instance returning None -> no run, but main still restored."""
    import agent_cascade.api_integration as ai
    monkeypatch.setattr(ai, 'create_main_agent_instance',
                        lambda **kw: None)

    result = job_driver.run_job(FakePool(), JOB, 'hi')

    assert result['status'] == 'error'
    assert result.get('reason') == 'mint-failed'
    assert calls['run'] == []          # never ran
    assert calls['activate'] == [(MAIN_ENV, True, True, True)]  # still restored


def test_run_job_skips_when_no_parkable_stack(calls, monkeypatch):
    """park_active_stack -> None means nothing to swap: skip, touch nothing."""
    monkeypatch.setattr(job_driver.snapshot, 'park_active_stack',
                        lambda pool, **kw: None)
    pool = FakePool()
    pool._pending_swap_event.set()  # simulate park having latched before returning None
    result = job_driver.run_job(pool, JOB, 'hi')

    assert result == {'status': 'skipped', 'reason': 'no-parkable-active-stack'}
    # Returned before mint/run/restore: no instance minted, nothing registered or
    # run, and main was never activated (it was never parked).
    assert len(pool.instances) == 0
    assert calls['register'] == []
    assert calls['run'] == []
    assert calls['activate'] == []
    # BUG: the capture-None path must un-latch the swap event (mirrors swap_stack
    # abort path, snapshot.py:2059-2061). A leaked latch would strand every
    # future turn at the boundary.
    assert not pool._pending_swap_event.is_set(), \
        'capture-None path must clear _pending_swap_event'


def test_run_job_forces_and_restores_effort_notch(monkeypatch, calls):
    """The job's effort notch is forced onto pool.settings.effort_level for the run
    (visible to the engine mid-turn) and restored to the prior value afterwards."""
    seen = []

    def run_capture(pool, name, prompt, ui_cfg):
        seen.append(pool.settings.effort_level)   # what the engine sees during the run
        return iter([])

    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn', run_capture)
    pool = FakePool()
    pool.settings = SimpleNamespace(effort_level='ultra')
    result = job_driver.run_job(pool, dict(JOB, effort='low'), 'hi')

    assert result['status'] == 'ok'
    assert seen == ['low']                          # notch forced for the run
    assert pool.settings.effort_level == 'ultra'    # restored afterwards


def test_run_job_effort_override_beats_job_notch(monkeypatch, calls):
    """A per-trigger effort override wins over the job definition's own notch."""
    seen = []
    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn',
        lambda pool, name, prompt, ui_cfg: (seen.append(pool.settings.effort_level), iter([]))[1])
    pool = FakePool()
    pool.settings = SimpleNamespace(effort_level='medium')
    job_driver.run_job(pool, dict(JOB, effort='low'), 'hi', effort='high')

    assert seen == ['high']                          # override applied
    assert pool.settings.effort_level == 'medium'    # restored to the prior value


def test_run_job_skips_effort_toggle_without_a_notch(calls):
    """No job effort and no override -> the dial is left exactly as it was."""
    pool = FakePool()
    pool.settings = SimpleNamespace(effort_level='medium')
    assert job_driver.run_job(pool, dict(JOB), 'hi')['status'] == 'ok'
    assert pool.settings.effort_level == 'medium'    # never toggled


def test_run_job_restores_notch_on_mint_failure(monkeypatch, calls):
    """Even when instance minting fails, the finally still restores the notch."""
    seen = []

    def run_capture(pool, name, prompt, ui_cfg):
        seen.append(pool.settings.effort_level)      # engine's view during the run
        return iter([])

    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn', run_capture)
    # Mint returns None -> run_job reports an error, but the notch must come back.
    monkeypatch.setattr(
        'agent_cascade.api_integration.create_main_agent_instance',
        lambda pool, instance_name, system_message_content, max_turns=None: None)
    pool = FakePool()
    pool.settings = SimpleNamespace(effort_level='ultra')
    result = job_driver.run_job(pool, dict(JOB, effort='high'), 'hi')

    assert result['status'] != 'ok'                  # mint failed
    assert seen == []                                # never reached the run
    assert pool.settings.effort_level == 'ultra'     # notch restored despite the failure


def test_run_job_handles_missing_prior_effort_level(monkeypatch, calls):
    """A settings object with no prior effort_level restores to None, not a crash.

    Real pools always carry the dataclass default, but a bare settings stub models the
    None-restore path; the engine coerces None -> EFFORT_LEVEL_DEFAULT, so it is safe.
    """
    seen = []

    def run_capture(pool, name, prompt, ui_cfg):
        seen.append(pool.settings.effort_level)
        return iter([])

    monkeypatch.setattr(
        'agent_cascade.api_integration_pkg.runner.execute_agent_turn', run_capture)
    pool = FakePool()
    pool.settings = SimpleNamespace()                 # no effort_level attribute
    result = job_driver.run_job(pool, dict(JOB, effort='medium'), 'hi')

    assert result['status'] == 'ok'
    assert seen == ['medium']                         # notch forced for the run
    assert pool.settings.effort_level is None         # restored to the absent prior value


def test_harvest_returns_last_nonempty_assistant():
    """Harvest ignores non-assistant / blank turns and returns the last real answer."""
    pool = FakePool()
    pool.instances['j'] = FakeInstance('j', [
        Message(role=SYSTEM, content='sys'),
        Message(role=ASSISTANT, content='first'),
        Message(role=ASSISTANT, content='   '),          # blank -> skipped
        Message(role=ASSISTANT, content='last real one'),
    ])
    assert job_driver._harvest_last_assistant(pool, 'j') == 'last real one'
    assert job_driver._harvest_last_assistant(pool, 'missing') is None


def test_render_prompt_variants():
    """Default '{payload}' is identity; dict payload feeds named + JSON fields."""
    assert job_driver._render_prompt('{payload}', 'hi') == 'hi'
    assert job_driver._render_prompt('Say: {payload}', 'hi') == 'Say: hi'
    assert job_driver._render_prompt('{greeting} {payload}',
                                     {'greeting': 'yo'}) == 'yo {"greeting": "yo"}'
    # template referencing a missing field falls back to raw payload (no abort)
    assert job_driver._render_prompt('{missing}', 'raw') == 'raw'


# ──────────────────────────────────────────────────────────────────────────────
# Smoke test: execute_agent_turn actually runs a real turn to completion.
# ──────────────────────────────────────────────────────────────────────────────

def _build_real_pool(tmp_path):
    """A real AgentPool (real queue + real engine) pointed at an unreachable endpoint.

    The base URL never gets hit because the LLM seam below is stubbed; it only needs
    a valid router/pool so the engine's own machinery is exercised for real.
    """
    from agent_cascade.agent_pool import AgentPool
    from agent_cascade.api_router import APIEndpoint, APIRouter

    llm_cfg = {
        'model': 'mock', 'api_base': 'http://127.0.0.1:9/v1',
        'model_server': 'http://127.0.0.1:9/v1', 'api_key': 'EMPTY',
    }
    router = APIRouter(default_llm_cfg=llm_cfg, config_dir=str(tmp_path))
    with router._lock:
        router.endpoints.clear()
        router.agent_priorities.clear()
        router._agent_types_with_priorities.clear()
    ep = APIEndpoint(id='ep0', name='conc0', api_base=llm_cfg['api_base'],
                     model='mock', concurrency_limit=0, enabled=True)
    router.add_endpoint(ep)
    router.default_llm_cfg = ep.to_llm_cfg()
    return AgentPool(llm_cfg, agents_dir=str(tmp_path), api_router=router)


def test_execute_agent_turn_runs_to_completion_with_stubbed_llm(monkeypatch, tmp_path):
    """Drive a REAL execute_agent_turn to generator exhaustion, no HTTP.

    Discriminators (non-vacuity): assert the EXACT stubbed string lands as the final
    assistant message AND the instance reaches IDLE. A green test that never reached
    the LLM seam would not carry 'done', and a stranded run would not be IDLE.
    """
    from agent_cascade.api_integration import create_main_agent_instance
    from agent_cascade.api_integration_pkg.runner import execute_agent_turn

    pool = _build_real_pool(tmp_path)
    inst = create_main_agent_instance(
        pool, 'job-smoke', system_message_content='You are a quick assistant.',
        max_turns=2)
    # Defensive: make sure the swap latch is clear so the turn-boundary gate never
    # breaks the run (ENABLE_STACK_SWAP defaults on).
    latch = getattr(pool, '_pending_swap_event', None)
    if latch is not None:
        latch.clear()

    def stub(self, instance, llm_messages):
        yield Message(role=ASSISTANT, content='done')

    monkeypatch.setattr(ExecutionEngine, '_call_llm_with_injection', stub)

    yielded = list(execute_agent_turn(pool, inst.instance_name, 'hi there', {'max_tokens': 128}))

    assert yielded, 'execute_agent_turn should yield at least one state update'
    assistant = [m for m in reversed(inst.conversation)
                 if getattr(m, 'role', None) == ASSISTANT]
    assert assistant, f'no assistant message landed; conv={[m.role for m in inst.conversation]}'
    assert 'done' in (assistant[-1].content or ''), \
        f'stubbed final answer missing: {assistant[-1].content!r}'
    from agent_cascade.agent_instance import AgentState
    assert inst.state == AgentState.IDLE, \
        f'turn did not terminate cleanly: state={inst.state}'


# ──────────────────────────────────────────────────────────────────────────────
# on_complete callback (the /quick WebUI completion-notification path). These pin the
# contract the UI depends on: it fires exactly once, in the finally AFTER activate_stack,
# with the result carrying the restored main's root id — and a raising callback never
# corrupts the result. ``order`` makes "after restore" observable, not assumed.
# ──────────────────────────────────────────────────────────────────────────────


def _stub_job_seams(monkeypatch, *, run_impl=None, main_sid='MainMain'):
    """Patch every ``run_job`` seam with a ``stack_id``-bearing main envelope.

    Unlike the shared ``calls`` fixture's opaque ``MAIN_ENV``, the envelope here carries
    ``stack_id`` so the restoration path surfaces ``result['main_stack_root']``.
    Returns ``(pool, order)``, where ``order`` records activate_stack and any on_complete
    fire the caller appends, so the "callback ran after the restore" invariant is checked.
    """
    env = SimpleNamespace(stack_id=main_sid)
    order = []
    parked = []

    def park(pool, *, trigger='swap', stack_id=None, **kw):
        parked.append(trigger)
        return env if len(parked) == 1 else None  # first parks main, second parks the job

    def activate(pool, envelope, *, gate_checked=False, normalize_states=False,
                 resume_on_activate=False):
        order.append(('activate', envelope, gate_checked, normalize_states))

    def create(pool, instance_name, system_message_content, max_turns=None, agent_class=None):
        inst = FakeInstance(instance_name)
        inst.agent_class = agent_class
        pool.instances[instance_name] = inst
        return inst

    def run(pool, name, prompt, ui_cfg):
        if run_impl is not None:
            return run_impl(pool, name, prompt, ui_cfg)
        pool.instances[name].conversation.append(Message(role=ASSISTANT, content='final answer'))
        return iter([])

    monkeypatch.setattr(job_driver.snapshot, 'park_active_stack', park)
    monkeypatch.setattr(job_driver.snapshot, 'activate_stack', activate)
    monkeypatch.setattr(job_driver.snapshot, 'register_active_stack', lambda *a, **k: None)
    import agent_cascade.api_integration as ai
    import agent_cascade.api_integration_pkg.runner as runner_mod
    monkeypatch.setattr(ai, 'create_main_agent_instance', create)
    monkeypatch.setattr(runner_mod, 'execute_agent_turn', run)
    return FakePool(), order


def test_run_job_fires_on_complete_after_activate_with_main_id(monkeypatch):
    """on_complete fires exactly once, strictly AFTER activate_stack, with the main id."""
    pool, order = _stub_job_seams(monkeypatch)
    seen = []

    def on_complete(result):
        order.append(('on_complete', result['status'], result.get('main_stack_root')))
        seen.append(dict(result))

    result = job_driver.run_job(pool, dict(JOB), 'hi', on_complete=on_complete)

    assert result['status'] == 'ok'
    assert result['main_stack_root'] == 'MainMain'
    # Sequence is load-bearing: the UI re-syncs only after the pool is restored.
    assert [e[0] for e in order] == ['activate', 'on_complete']
    assert order[1] == ('on_complete', 'ok', 'MainMain')
    assert seen == [result]  # the very result run_job returns


def test_run_job_fires_on_complete_when_job_raises(monkeypatch):
    """Even on job failure the finally runs activate_stack then on_complete exactly once."""
    def boom(pool, name, prompt, ui_cfg):
        raise RuntimeError('job blew up')

    pool, order = _stub_job_seams(monkeypatch, run_impl=boom)
    seen = []

    def on_complete(result):
        order.append(('on_complete',))
        seen.append(result)

    result = job_driver.run_job(pool, dict(JOB), 'hi', on_complete=on_complete)

    assert result['status'] == 'error'
    assert [e[0] for e in order] == ['activate', 'on_complete']
    assert len(seen) == 1 and seen[0]['status'] == 'error'


def test_run_job_survives_raising_on_complete(monkeypatch):
    """A faulty callback must be swallowed: result is intact and nothing propagates."""
    pool, _order = _stub_job_seams(monkeypatch)

    def bad_callback(result):
        raise ValueError('callback is broken')

    result = job_driver.run_job(pool, dict(JOB), 'hi', on_complete=bad_callback)
    assert result['status'] == 'ok'
    assert result['main_stack_root'] == 'MainMain'


def test_run_job_derives_ws_wiring_from_on_complete_callback(calls, monkeypatch):
    """The WebUI /quick shape: ws_handlers hands run_job an on_complete callback
    CARRYING _send_queue/_loop as attributes, and run_job derives the WS wiring
    from them (top of run_job). The derivation must land the same computed
    ``resume_on_activate=False`` as the direct-kwarg shape — otherwise the freeze
    driver fires at activation and double-drives the streaming resume thread."""
    pool = FakePool()
    pool.enqueue_message = lambda *a, **k: None

    def unified(**kwargs):
        return iter([])

    monkeypatch.setattr('agent_cascade.run_agent_unified.run_agent_thread_unified', unified)

    def on_complete(result):
        pass

    on_complete._send_queue = SimpleNamespace()  # attribute carrier, as in ws_handlers
    on_complete._loop = SimpleNamespace()

    result = job_driver.run_job(pool, dict(JOB), 'hi', on_complete=on_complete)

    assert result['status'] == 'ok'
    # Derived WS wiring: the job's turn went through the streaming seam.
    assert calls['run'] == []
    assert calls['activate'] == [(MAIN_ENV, True, True, False)]
