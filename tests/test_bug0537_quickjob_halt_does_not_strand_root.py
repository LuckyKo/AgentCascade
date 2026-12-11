"""BUG_0537 — a quick-job compression-halt must NOT abort the root's run.

A quick job ``/quick`` cooperatively halts the endpoint competitors (holders +
waiters) via ``pool.halt_instances_by_names`` so the job can use the slot. That halt
is a SUSPENSION owned by ``_compression_halted``: the engine parks in
``_wait_for_compression_to_clear`` (saves KV, releases the slot, wakes on the resume
Event) and then continues IN PLACE.

The WS consumer loop in ``run_agent_thread_unified`` used to treat
``instance_name in pool._halted_instances`` as a terminal stop. Every streaming tick
of an in-flight reasoning turn therefore broke that loop, and its ``finally`` closed
the engine generator mid-turn: the turn was discarded and the instance stayed IDLE
with no thread for the resume to wake — the root agent was stranded (BUG_0537).

These tests pin the split: compression-halt → keep consuming (the engine parks);
manual halt (compression-corruption / security safety halts, and the stack-swap
park, all of which add ``_halted_instances`` without a compression claim) → stop.
"""

import threading
import types

from unittest.mock import patch


def _make_pool(name='root', *, halted=(), compression_halted=()):
    inst = types.SimpleNamespace(conversation=[object()])

    class _Pool:
        stopped = False
        _run_generation = 1
        _instance_threads = {}
        _instance_threads_lock = threading.Lock()

        def __init__(self):
            self._execution = types.SimpleNamespace(_state_lock=threading.Lock(), active_stack=[])
            self._halted_instances = set(halted)
            self._compression_halted = set(compression_halted)
            self.instances = {name: inst}
            self._ws_send_queue = None
            self._ws_loop = None

        def get_instance(self, inst_name):
            return self.instances.get(inst_name)

        def is_instance_terminated(self, inst_name):
            return False

        def is_instance_halted(self, inst_name):
            return inst_name in self._halted_instances

    return _Pool()


def _drive(pool, name, consumed, tick_count=3):
    """Run the unified consumer loop against a fake engine generator.

    The fake generator records each tick it yields. The consumer checks its own stop
    predicate AFTER each yield, so a premature break shows up as fewer recorded ticks.
    """
    import agent_cascade.api_integration as ai_pkg
    import agent_cascade.run_agent_unified as rau

    def _fake_engine_run(**_kwargs):
        for tick in range(tick_count):
            consumed.append(tick)
            yield ([], False)

    with patch.object(ai_pkg, 'run_agent_in_pool_with_recovery',
                      side_effect=lambda **kw: _fake_engine_run(**kw)), \
         patch.object(ai_pkg, '_apply_ui_config', lambda *a, **k: None), \
         patch.object(ai_pkg, 'broadcast_stream_update', return_value=(0.0, 0)), \
         patch.object(rau, '_reset_run_scoped_tg_state', lambda inst: None), \
         patch.object(rau, '_guarded_rearm', lambda *a, **k: False):
        rau.run_agent_thread_unified(
            pool=pool,
            instance_name=name,
            system_message_content=None,
            ui_cfg={},
            send_queue=None,
            loop=None,
            emit_done=False,
        )


def test_compression_halt_does_not_abort_the_root_run():
    """Compression-halt (quick-job claim) is a suspension: consume every tick."""
    pool = _make_pool(halted={'root'}, compression_halted={'root'})
    consumed = []

    _drive(pool, 'root', consumed)

    assert consumed == [0, 1, 2], (
        'a compression-halted instance must keep its run alive (the engine parks and '
        'resumes in place); the consumer loop must not break and close the generator')


def test_manual_halt_still_stops_the_run():
    """A manual halt (not compression-owned) is still terminal for the run."""
    pool = _make_pool(halted={'root'})
    consumed = []

    _drive(pool, 'root', consumed)

    assert consumed == [0], 'a manual halt must stop the run after the current tick'


def test_global_stop_still_stops_the_run():
    """No regression on the ordinary stop path."""
    pool = _make_pool()
    consumed = []
    import agent_cascade.api_integration as ai_pkg
    import agent_cascade.run_agent_unified as rau

    def _fake_engine_run(**_kwargs):
        for tick in range(3):
            consumed.append(tick)
            pool.stopped = True  # Stop lands mid-turn
            yield ([], False)

    with patch.object(ai_pkg, 'run_agent_in_pool_with_recovery',
                      side_effect=lambda **kw: _fake_engine_run(**kw)), \
         patch.object(ai_pkg, '_apply_ui_config', lambda *a, **k: None), \
         patch.object(ai_pkg, 'broadcast_stream_update', return_value=(0.0, 0)), \
         patch.object(rau, '_reset_run_scoped_tg_state', lambda inst: None), \
         patch.object(rau, '_guarded_rearm', lambda *a, **k: False):
        rau.run_agent_thread_unified(
            pool=pool,
            instance_name='root',
            system_message_content=None,
            ui_cfg={},
            send_queue=None,
            loop=None,
            emit_done=False,
        )

    assert consumed == [0]


def test_compression_halt_cleared_mid_run_keeps_going():
    """Mirror the resume: once the compression halt clears, later ticks still flow.

    The consumer reads the live pool sets on every check, so the resume is observed
    without restarting the run (the parked engine continues in place).
    """
    pool = _make_pool(halted={'root'}, compression_halted={'root'})
    consumed = []
    import agent_cascade.api_integration as ai_pkg
    import agent_cascade.run_agent_unified as rau

    def _fake_engine_run(**_kwargs):
        for tick in range(3):
            consumed.append(tick)
            if tick == 0:
                # Simulate the quick-job finally resume landing during the turn.
                pool._compression_halted.discard('root')
                pool._halted_instances.discard('root')
            yield ([], False)

    with patch.object(ai_pkg, 'run_agent_in_pool_with_recovery',
                      side_effect=lambda **kw: _fake_engine_run(**kw)), \
         patch.object(ai_pkg, '_apply_ui_config', lambda *a, **k: None), \
         patch.object(ai_pkg, 'broadcast_stream_update', return_value=(0.0, 0)), \
         patch.object(rau, '_reset_run_scoped_tg_state', lambda inst: None), \
         patch.object(rau, '_guarded_rearm', lambda *a, **k: False):
        rau.run_agent_thread_unified(
            pool=pool,
            instance_name='root',
            system_message_content=None,
            ui_cfg={},
            send_queue=None,
            loop=None,
            emit_done=False,
        )

    assert consumed == [0, 1, 2]
