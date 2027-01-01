"""BUG_0323 S3: fleet rehydration & restore engine (D-CONTINUE).

Covers the restore-side contract from plan §9:
  9.1 round-trip (capture → disk → load → dismiss → restore) re-forms identity,
      conversations, topology, KV arm, and message queues — and the captured
      _last_actual_token_count SURVIVES the log re-attach (rebuild_conversation
      zeroes it, so restore re-applies it).
  9.2 wall↔monotonic clock projection is an exact inverse, and the 0.0 sentinel
      passes through EXACTLY on both sides.
  9.3 D-CONTINUE: active_stack / children / blocked parents re-formed, and the
      execution-graph m2 invariant holds (pool._instance_threads untouched, no
      threads spawned).
  9.4 log-integrity gate REFUSES (zero mutation) when a referenced log diverged.
  9.5 KV restore is fail-closed per instance; an unrestorable KV never blocks the
      other instances' rehydration.
  9.6 restore is a byte-identical no-op when ENABLE_STACK_SWAP is off.
  9.7 a name collision against a live instance is refused before any mutation.
"""

import json
import logging
import os
import threading
from pathlib import Path

import pytest

from agent_cascade import settings, snapshot, state_ops
from agent_cascade.agent_instance import AgentState
from agent_cascade.session_file import load_session_file
from agent_cascade.snapshot import (
    SnapshotIntegrityError,
    capture_fleet_snapshot,
    monotonic_to_wall,
    restore_fleet_snapshot,
    wall_to_monotonic,
)
from tests._snapshot_fleet_double import (
    CAPABLE_CFG,
    KV_TS,
    LoggerDouble,
    PoolDouble,
    ROOT,
    make_fleet,
    make_instance,
    point_sessions_dir,
    register,
    seed_root_manifest,
    write_jsonl,
)

WORKER = 'coder_worker1'
PARKED = 'coder_parked'
PLAIN = 'coder_plain'
FLEET = {ROOT, WORKER, PARKED, PLAIN}

# ── Mirror-pair pin for _capture_instance <-> _instantiate_instance ──────────
# These two functions are a hand-maintained mirror: they enumerate the same
# persisted field names in two block-structured pass-throughs, kept in lock-step
# by hand. The constants below pin that mirror so a field renamed/dropped on one
# side goes RED instead of surfacing as a silent KeyError at restore or a dropped
# field at capture. (log and kv are passed INTO _capture_instance as arguments and
# carried through the snapshot verbatim — they are not blocks the capture body
# builds, so they are deliberately absent from _CAPTURED_SCHEMA.)

# Exact per-block key sets _capture_instance must emit (asserted both directions).
_CAPTURED_SCHEMA = {
    'identity': {'instance_name', 'agent_class', 'parent_instance',
                 'nest_depth', 'display_name', 'birth_stamp'},
    'clocks': {'created_at', 'last_activity', 'system_started_at', 'kv_birth_ts',
               'prompt_cache_key'},
    'state': {'state', 'is_terminated', 'terminated_reason', 'restricted_shell',
              'effort_level_override', 'auto_effort_score'},
    'compression': {'compression_summary', 'force_compress_count',
                    'force_compress_fail_streak', 'last_force_compress_time',
                    'last_force_compress_fail_at', 'last_kv_save_ts'},
    'system_prompt': {'system_prompt_frozen', 'system_prompt_initialized'},
    'token_counters': {'last_actual_token_count', 'allocated_max_input_tokens',
                       'current_turn', 'turn_consumed'},
    'budget': {'max_turns', 'token_budget', 'budget_unit', 'token_warned_50',
               'token_warned_90', 'token_final_fired', 'token_last_warn_past'},
    'loop_detection': {'loop_rollback_count', 'suppress_loop_detection_next_turn',
                       'fuzzy_warn_armed', 'fuzzy_warn_last_turn',
                       'fuzzy_escalation_armed'},
    'mcp': {'discovered_mcp_tools', 'unloaded_mcp_tools', 'mcp_unload_seq'},
    'memory_hints': {'memories_read', 'skill_hint_counts',
                     'last_memory_hint_turn', 'last_skill_hint_turn'},
    'llm_override': {'generate_cfg_override'},
}

# Captured keys NOT read back by _instantiate_instance — each is consumed by a
# different restore phase, so a future change that moves it must keep it here or
# wire the read in _instantiate_instance. key -> where it is consumed.
_DEFERRED_KEYS = {
    'identity.birth_stamp':                          'log / display metadata (informational only)',
    'token_counters.last_actual_token_count':        're-applied by Phase 5a after _reattach_instance_log (rebuild_conversation zeroes it)',
    'mcp.discovered_mcp_tools':                       'passed to _reattach_instance_log via mcp_block (Phase 5a)',
    'mcp.unloaded_mcp_tools':                         'passed to _reattach_instance_log via mcp_block (Phase 5a)',
    'mcp.mcp_unload_seq':                             'passed to _reattach_instance_log via mcp_block (Phase 5a)',
}

# The block.key set _instantiate_instance actually indexes, derived from its body
# (every snap.<block>[...]/.get(...) and cm/tc/ld/mh[...] access). Together with
# _DEFERRED_KEYS this is an exact partition of _CAPTURED_SCHEMA — that equality is
# the "no silent drop" net.
_INSTANTIATE_READ_KEYS = {
    'identity.instance_name', 'identity.agent_class', 'identity.parent_instance',
    'identity.nest_depth', 'identity.display_name',
    'clocks.created_at', 'clocks.last_activity', 'clocks.system_started_at',
    'clocks.kv_birth_ts', 'clocks.prompt_cache_key',
    'state.state', 'state.is_terminated', 'state.terminated_reason',
    'state.restricted_shell', 'state.effort_level_override', 'state.auto_effort_score',
    'compression.compression_summary', 'compression.force_compress_count',
    'compression.force_compress_fail_streak', 'compression.last_force_compress_time',
    'compression.last_force_compress_fail_at', 'compression.last_kv_save_ts',
    'system_prompt.system_prompt_frozen', 'system_prompt.system_prompt_initialized',
    'token_counters.allocated_max_input_tokens', 'token_counters.current_turn',
    'token_counters.turn_consumed',
    'budget.max_turns', 'budget.token_budget', 'budget.budget_unit',
    'budget.token_warned_50', 'budget.token_warned_90', 'budget.token_final_fired',
    'budget.token_last_warn_past',
    'loop_detection.loop_rollback_count', 'loop_detection.suppress_loop_detection_next_turn',
    'loop_detection.fuzzy_warn_armed', 'loop_detection.fuzzy_warn_last_turn',
    'loop_detection.fuzzy_escalation_armed',
    'memory_hints.memories_read', 'memory_hints.skill_hint_counts',
    'memory_hints.last_memory_hint_turn', 'memory_hints.last_skill_hint_turn',
    'llm_override.generate_cfg_override',
}



@pytest.fixture(autouse=True)
def _enable_swap(monkeypatch):
    """Restore is gated OFF by default; enable it for every test except 9.6."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)


@pytest.fixture
def pool(tmp_path):
    return PoolDouble(log_dir=tmp_path)


def _saver(inst, kv_cfg):
    """KV saver double — emits a coherent, save-capable kv_block for a streaming instance."""
    return {
        'capable': True,
        'saved': True,
        'reason': None,
        'label': state_ops.kv_save_label(inst),
        'endpoint_cfg': {'api_base': CAPABLE_CFG['api_base'], 'model': CAPABLE_CFG['model']},
    }


def _write_all(tmp_path, pool, count=4):
    for name, path in [(n, tmp_path / p) for n, p in
                       [(ROOT, 'maine.jsonl'), (WORKER, 'worker.jsonl'),
                        (PARKED, 'parked.jsonl'), (PLAIN, 'plain.jsonl')]]:
        write_jsonl(path, name, count)


def _dismiss(pool):
    """Simulate process death: wipe in-memory fleet, leave the on-disk logs intact."""
    with pool._pool_lock:
        pool.instances.clear()
        pool.instance_summaries.clear()
        pool.terminated_instances.clear()
    pool.children.clear()
    pool._execution.active_stack.clear()
    pool._halted_instances.clear()
    pool._compression_halted.clear()
    with pool._queue_lock:
        pool.message_queues.clear()


# ── 9.1 round-trip ───────────────────────────────────────────────────────────

def test_roundtrip_rehydrates_fleet(pool, tmp_path, monkeypatch):
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=(WORKER,))
    pool.instances[WORKER]._last_actual_token_count = 7   # must survive re-attach
    write_jsonl(tmp_path / 'maine.jsonl', ROOT, 12)
    write_jsonl(tmp_path / 'worker.jsonl', WORKER, 5)
    write_jsonl(tmp_path / 'parked.jsonl', PARKED, 2)
    write_jsonl(tmp_path / 'plain.jsonl', PLAIN, 1)
    pool.message_queues[WORKER] = ['ping', 'pong']

    env = capture_fleet_snapshot(pool, kv_saver=_saver)
    # BUG_0478: state persists as the ROOT manifest's embedded ``stack_state``; the
    # JSON round-trip through _envelope_from_stack_state covers the serialization
    # leg the old write_snapshot_to_disk/load_snapshot_from_disk pair covered.
    reloaded = snapshot._envelope_from_stack_state(json.loads(json.dumps(env.to_dict())))

    names_before = set(pool.instances)
    _dismiss(pool)
    restore_fleet_snapshot(pool, reloaded)

    assert set(pool.instances) == set(reloaded.instances)
    root = pool.instances[ROOT]
    assert root.agent_class == 'orchestrator'
    assert root.display_name == 'Maine'
    assert root.parent_instance is None
    assert root._nest_depth == 0
    worker = pool.instances[WORKER]
    assert worker.parent_instance == ROOT
    assert worker._nest_depth == 1

    # conversations re-attached from the real on-disk logs
    assert len(root.conversation) == 12
    assert len(worker.conversation) == 5
    # token count survived rebuild_conversation (which zeroes it) — re-applied after re-attach
    assert worker._last_actual_token_count == 7

    # topology re-formed
    assert pool.children[ROOT] == [WORKER, PARKED, PLAIN]
    assert root._child_instances == [WORKER, PARKED, PLAIN]

    # KV verify+arm (no HTTP): engine consumes this at turn start
    assert worker._state_label == f'{WORKER}_{KV_TS}'
    assert worker._last_endpoint_config['state_save_enabled'] is True
    assert worker._last_endpoint_config['api_base'] == CAPABLE_CFG['api_base']
    assert pool.instances[PARKED]._state_label is None   # not streaming → not armed

    # S1 identity carry: names restored verbatim (stamped root stays stamped, clean
    # roots stay clean), pool back-ref re-seeded.
    assert set(pool.instances) == names_before
    for name in names_before:
        assert pool.instances[name].instance_name == name
    for inst in pool.instances.values():
        assert inst._pool_ref is pool                      # back-reference re-seeded

    # message queues re-enqueued in FIFO order
    assert pool.message_queues[WORKER] == ['ping', 'pong']


def test_clean_identity_fleet_restores_verbatim(pool, tmp_path, monkeypatch):
    """A fleet whose root carries a CLEAN identity (no birth stamp) round-trips
    exactly — the restore engine never mints a stamp onto a clean name."""
    import agent_cascade.state_ops as state_ops

    clean_root, clean_worker = 'Maine', 'coder_worker1'
    root = make_instance(clean_root, agent_class='orchestrator', display='Maine',
                         depth=0, cfg=CAPABLE_CFG)
    worker = make_instance(clean_worker, agent_class='coder', parent=clean_root,
                           depth=1, cfg=CAPABLE_CFG)
    for inst in (root, worker):
        inst._llm_call_active = False
        register(pool, inst)
    pool.instance_loggers = {
        clean_root: LoggerDouble(str(tmp_path / 'maine.jsonl')),
        clean_worker: LoggerDouble(str(tmp_path / 'worker.jsonl')),
    }
    pool.children = {clean_root: [clean_worker]}

    monkeypatch.setattr(state_ops, 'resolve_held_endpoint', lambda p, inst: None)

    write_jsonl(tmp_path / 'maine.jsonl', clean_root, 6)
    write_jsonl(tmp_path / 'worker.jsonl', clean_worker, 3)
    pool.message_queues[clean_worker] = ['hi']

    env = capture_fleet_snapshot(pool, kv_saver=_saver)
    reloaded = snapshot._envelope_from_stack_state(json.loads(json.dumps(env.to_dict())))

    names_before = set(pool.instances)
    _dismiss(pool)
    restore_fleet_snapshot(pool, reloaded)

    assert set(pool.instances) == {clean_root, clean_worker}
    assert pool.instances[clean_root].instance_name == clean_root    # clean, not stamped
    assert pool.instances[clean_worker].instance_name == clean_worker
    assert pool.instances[clean_root].display_name == 'Maine'
    for inst in pool.instances.values():
        assert inst._pool_ref is pool


# ── 9.2 clock projection + sentinel ─────────────────────────────────────────

def test_wall_to_monotonic_exact_inverse_and_sentinel():
    W, M = 1000.0, 400.0
    for v in (123.456, 0.001, 1e6):
        assert wall_to_monotonic(monotonic_to_wall(v, now_wall=W, now_mono=M),
                                 now_wall=W, now_mono=M) == pytest.approx(v)
    # sentinel parity: falsy passes through EXACTLY on both sides
    assert monotonic_to_wall(0.0, now_wall=W, now_mono=M) == 0.0
    assert wall_to_monotonic(0.0, now_wall=W, now_mono=M) == 0.0


def test_clock_projection_survives_capture_restore(pool, tmp_path, monkeypatch):
    # M3: a cross-process monotonic-origin shift changes the RAW monotonic value of
    # every clock — only the WALL projection is invariant. Capture at origin (1000, 400),
    # restore at a SHIFTED origin (1005, 900), then assert projection equality (<1.0s).
    def _frozen(t, m):
        # BUG_0345 added time.perf_counter() to _capture_log_reference (timing-log only);
        # a constant makes elapsed==0, which neither logs nor affects the projection math.
        return type('T', (), {'time': staticmethod(lambda: t),
                              'monotonic': staticmethod(lambda: m),
                              'perf_counter': staticmethod(lambda: 0.0)})
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    root, parked = pool.instances[ROOT], pool.instances[PARKED]
    # ROOT carries all four NON-zero projected clocks; PARKED carries 0.0 sentinels.
    root.created_at = 250.0
    root.last_activity = 500.0
    root._last_force_compress_time = 600.0
    root._last_force_compress_fail_at = 700.0
    for field in ('last_activity', '_last_force_compress_time', '_last_force_compress_fail_at'):
        setattr(parked, field, 0.0)               # "never happened" sentinels
    _write_all(tmp_path, pool, count=3)

    # CAPTURE at origin (1000, 400) — the envelope stores each clock's wall projection.
    monkeypatch.setattr(snapshot, 'time', _frozen(1000.0, 400.0))
    env = capture_fleet_snapshot(pool)
    captured = {
        'created_at': env.instances[ROOT].clocks['created_at'],
        'last_activity': env.instances[ROOT].clocks['last_activity'],
        '_last_force_compress_time': env.instances[ROOT].compression['last_force_compress_time'],
        '_last_force_compress_fail_at': env.instances[ROOT].compression['last_force_compress_fail_at'],
    }
    assert captured['created_at'] != 250.0        # projected wall time, not the raw monotonic

    _dismiss(pool)
    # RESTORE at a DIFFERENT monotonic origin: raw values must shift, projections must not.
    RW, RM = 1005.0, 900.0
    monkeypatch.setattr(snapshot, 'time', _frozen(RW, RM))
    restore_fleet_snapshot(pool, env)
    nr = pool.instances[ROOT]

    # the raw monotonic is meaningless across the shift (origin moved ~500s) — that is M3.
    assert nr.created_at != pytest.approx(250.0)

    # projection equality: re-projecting the restored monotonic onto wall at the RESTORE
    # origin must land within 1.0s of the captured wall projection, for all four fields.
    for field, captured_wall in captured.items():
        restored_wall = monotonic_to_wall(getattr(nr, field), now_wall=RW, now_mono=RM)
        assert abs(restored_wall - captured_wall) < 1.0, field

    # sentinel parity: a 0.0 "never happened" clock restores to 0.0 EXACTLY, not epoch garbage.
    np = pool.instances[PARKED]
    assert np.last_activity == 0.0
    assert np._last_force_compress_time == 0.0
    assert np._last_force_compress_fail_at == 0.0


# ── 9.3 D-CONTINUE graph re-form + m2 ────────────────────────────────────────

def test_continue_reforms_execution_graph(pool, tmp_path, monkeypatch):
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=3)

    env = capture_fleet_snapshot(pool)
    captured_stack = [list(x) for x in env.pool_state.active_stack]

    sentinel_threads = object()
    pool._instance_threads = sentinel_threads   # m2: restore must never read/write this

    _dismiss(pool)
    threads_before = {t.name for t in threading.enumerate()}
    restore_fleet_snapshot(pool, env)
    new_threads = {t.name for t in threading.enumerate()} - threads_before

    assert [list(x) for x in pool._execution.active_stack] == captured_stack
    assert set(pool.children[ROOT]) == {WORKER, PARKED, PLAIN}
    # a parent with children on the stack is re-blocked (RUNNING), not parked
    assert pool.instances[ROOT].state == AgentState.RUNNING

    # m2 invariant: no live thread/slot handle resurrected, none spawned
    assert pool._instance_threads is sentinel_threads
    assert new_threads == set()


def test_idle_sibling_off_stack_stays_idle(pool, tmp_path, monkeypatch):
    # spec §649 / plan §6 "never blanket": an idle sibling that is OFF the captured
    # execution stack must stay IDLE and must NOT be put back on the stack.
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    pool.instances[PARKED].state = AgentState.IDLE            # idle sibling
    pool.active_stack[:] = [e for e in pool.active_stack if e[0] != PARKED]  # off the stack
    _write_all(tmp_path, pool, count=3)

    env = capture_fleet_snapshot(pool)
    assert PARKED not in [e[0] for e in env.pool_state.active_stack]   # precondition

    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    assert pool.instances[PARKED].state == AgentState.IDLE                # never blanket'd
    assert PARKED not in [e[0] for e in pool._execution.active_stack]     # still off the stack


# ── 9.4 log-integrity gate ───────────────────────────────────────────────────

def test_validate_envelope_integrity_raises_with_name_and_path(pool, tmp_path, monkeypatch):
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=4)
    env = capture_fleet_snapshot(pool)
    (tmp_path / 'worker.jsonl').write_text('{}\n', encoding='utf-8')   # diverged after capture
    with pytest.raises(SnapshotIntegrityError) as exc:
        snapshot.validate_envelope_integrity(env)
    msg = str(exc.value)
    assert WORKER in msg and 'worker.jsonl' in msg


def test_append_to_captured_log_is_tolerant_and_replays_tail(pool, tmp_path, monkeypatch):
    """BUG_0345 + BUG_0403: append-only growth of a captured log is now LEGAL, AND restore
    REPLAYS the appended tail. validate_log_reference is append-tolerant (size >= offset with
    an intact captured prefix is valid); the restored session must carry the live log's latest
    count, not just the periodic-checkpoint prefix — the previously-ignored appended turn was
    the BUG_0400(b)/BUG_0403 tail-loss defect.

    (Re-frames the S3 append-REFUSAL test, then the BUG_0345 "drop the append" test. Truncation
    and missing-path refusals are unchanged.)"""
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=4)
    env = capture_fleet_snapshot(pool)
    captured_count = env.instances[WORKER].log['message_count']
    assert captured_count == 4

    # Append one live turn AFTER capture: the on-disk log now holds one extra message.
    with open(tmp_path / 'worker.jsonl', 'a', encoding='utf-8') as f:
        f.write('{"role":"user","content":"extra"}\n')

    # Unit level: the reference validates (size > offset is normal for a live fleet).
    assert snapshot.validate_log_reference(env.instances[WORKER].log) is None
    # Envelope gate level: no longer refuses on append.
    snapshot.validate_envelope_integrity(env)

    _dismiss(pool)
    restore_fleet_snapshot(pool, env)
    # BUG_0403 tail-replay: the appended turn IS recovered, so the restored session carries
    # the live count (checkpoint + tail), not just the captured prefix.
    assert len(pool.instances[WORKER].conversation) == captured_count + 1


# ── boot/restore dangling tool-call closure (Phase 5f) ──────────────────────

def _write_dangling_call_log(path, instance_name):
    """Write a real JSONL log ending in an assistant function_call with NO matching
    FUNCTION result — the shape a SIGKILL leaves when the engine dies mid-tool before its
    orphan handler runs. Returns ``(message_count, function_id)``."""
    func_id = 'dangling-call-1'
    messages = [
        {'role': 'user', 'content': 'please run a command'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"command":"sleep 999"}'},
         'extra': {'function_id': func_id}},
    ]
    _write_raw_jsonl(path, instance_name, messages)
    return len(messages), func_id


def _write_answered_call_log(path, instance_name):
    """Write a well-formed JSONL log: an assistant function_call whose matching FUNCTION
    result IS present. Phase 5f must treat this as a strict no-op."""
    func_id = 'answered-call-1'
    messages = [
        {'role': 'user', 'content': 'run it'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{}'},
         'extra': {'function_id': func_id}},
        {'role': 'function', 'name': 'shell_cmd', 'content': 'ok',
         'extra': {'function_id': func_id}},
    ]
    _write_raw_jsonl(path, instance_name, messages)
    return len(messages), func_id


def _write_raw_jsonl(path, instance_name, message_dicts):
    """Write 1 metadata line + the given message-dict lines (raw tail control)."""
    lines = [json.dumps({'metadata': {'instance_name': instance_name}})]
    lines.extend(json.dumps(m) for m in message_dicts)
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


class _MirrorLogger:
    """LoggerDouble stand-in that ALSO exposes ``log_message``. Capture still resolves the
    log path through ``.log_path``; restore Phase 5f's JSONL mirror then appends the injected
    close here, so the on-disk mirror is observable without a real AgentInstanceLogger."""

    def __init__(self, path):
        self.log_path = str(path)
        self.logged = []

    def log_message(self, entry):
        self.logged.append(entry)


def _role(msg):
    """Read ``role`` off a rebuilt conversation entry (Message object or dict)."""
    return msg.get('role') if isinstance(msg, dict) else getattr(msg, 'role', None)


def _extra(msg):
    """Read the ``extra`` dict off a rebuilt conversation entry (Message object or dict)."""
    return (msg.get('extra') if isinstance(msg, dict) else getattr(msg, 'extra', None)) or {}


def test_restore_closes_dangling_tool_call_on_boot(pool, tmp_path, monkeypatch):
    """Boot/restore coherence (Phase 5f): a hard-killed session's log ends in an unpaired
    assistant function_call (no FUNCTION result). restore_fleet_snapshot must close it with
    exactly one paired killed FUNCTION result, and mirror that close to the on-disk JSONL, so
    the rebuilt conversation is valid-to-API."""
    from agent_cascade.llm.schema import FUNCTION

    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)                  # ROOT/PARKED/PLAIN well-formed
    n, func_id = _write_dangling_call_log(tmp_path / 'worker.jsonl', WORKER)
    mirror = _MirrorLogger(tmp_path / 'worker.jsonl')
    pool.instance_loggers[WORKER] = mirror               # observe Phase 5f's disk mirror

    env = capture_fleet_snapshot(pool)
    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    conv = pool.instances[WORKER].conversation
    fn = [m for m in conv if _role(m) == FUNCTION]
    assert len(fn) == 1, 'the dangling call must be closed by exactly one FUNCTION result'
    ex = _extra(fn[0])
    assert ex.get('function_id') == func_id, 'close must pair to the dangling call id'
    assert ex.get('tool_success') is False
    expected = snapshot.KILLED_TOOL_RESULT_TEXT.format(inst_name=WORKER)
    content = fn[0].get('content') if isinstance(fn[0], dict) else getattr(fn[0], 'content', None)
    assert content == expected
    assert len(conv) == n + 1, 'exactly the restored messages plus the one injected close'
    # On-disk mirror ran exactly once, mirroring the same close.
    assert len(mirror.logged) == 1, 'Phase 5f must mirror the injected close to disk once'
    assert _extra(mirror.logged[0]).get('function_id') == func_id


def test_restore_is_noop_on_wellformed_tool_log(pool, tmp_path, monkeypatch):
    """Strict no-op: a well-formed log where every function_call already has its matching
    FUNCTION result must be untouched by Phase 5f — no extra result, no disk mirror."""
    from agent_cascade.llm.schema import FUNCTION

    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    n, _ = _write_answered_call_log(tmp_path / 'worker.jsonl', WORKER)
    mirror = _MirrorLogger(tmp_path / 'worker.jsonl')
    pool.instance_loggers[WORKER] = mirror

    env = capture_fleet_snapshot(pool)
    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    conv = pool.instances[WORKER].conversation
    assert len(conv) == n, 'well-formed log must restore verbatim (no injected close)'
    assert sum(1 for m in conv if _role(m) == FUNCTION) == 1, "only the log's own result remains"
    assert mirror.logged == [], 'Phase 5f injects nothing -> nothing mirrored to disk'


def _write_repeated_name_dangling_log(path, instance_name):
    """Write a log with an EARLIER answered ``shell_cmd`` turn (call + matching FUNCTION
    result, same tool name) followed by a TRAILING dangling ``shell_cmd`` call (different id,
    no result). The old name-OR pairing predicate masked the trailing call because
    'shell_cmd' was already in ``answered_names`` from the earlier turn — the dominant
    SIGKILL-mid-tool case for any tool the agent used earlier. Returns
    ``(message_count, trailing_function_id, earlier_function_id)``."""
    earlier_id = 'answered-earlier-1'
    trailing_id = 'trailing-dangling-2'
    messages = [
        {'role': 'user', 'content': 'run ls then sleep'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"command":"ls"}'},
         'extra': {'function_id': earlier_id}},
        {'role': 'function', 'name': 'shell_cmd', 'content': 'listed',
         'extra': {'function_id': earlier_id}},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"command":"sleep 999"}'},
         'extra': {'function_id': trailing_id}},
    ]
    _write_raw_jsonl(path, instance_name, messages)
    return len(messages), trailing_id, earlier_id


def _content(msg):
    return msg.get('content') if isinstance(msg, dict) else getattr(msg, 'content', None)


def test_restore_closes_dangling_call_after_earlier_same_name_answer(pool, tmp_path, monkeypatch):
    """Reviewer-found regression: a trailing dangling ``shell_cmd`` whose NAME was already
    answered by an EARLIER turn must still be closed. The old predicate's name-OR suppressed
    it (same tool name present in ``answered_names`` from the earlier turn) -> it stayed open
    and the next LLM call 400s. This test goes RED if the name-OR is restored."""
    from agent_cascade.llm.schema import FUNCTION

    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    n, trailing_id, earlier_id = _write_repeated_name_dangling_log(
        tmp_path / 'worker.jsonl', WORKER)
    mirror = _MirrorLogger(tmp_path / 'worker.jsonl')
    pool.instance_loggers[WORKER] = mirror

    env = capture_fleet_snapshot(pool)
    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    conv = pool.instances[WORKER].conversation
    fn = [m for m in conv if _role(m) == FUNCTION]
    assert len(fn) == 2, 'the earlier answered result plus exactly one injected close'
    # The injected close pairs to the TRAILING call's id (id-pairing, not masked by name).
    closes = [m for m in fn if _extra(m).get('function_id') == trailing_id]
    assert len(closes) == 1, 'exactly one close for the trailing dangling call'
    assert _extra(closes[0]).get('tool_success') is False
    assert _content(closes[0]) == snapshot.KILLED_TOOL_RESULT_TEXT.format(inst_name=WORKER)
    # The earlier answered turn is untouched: its own result remains, never re-closed.
    earlier = [m for m in fn if _extra(m).get('function_id') == earlier_id]
    assert len(earlier) == 1, 'the earlier answered call must not be re-closed'
    assert _content(earlier[0]) == 'listed', 'the earlier answered result must be preserved verbatim'
    assert len(conv) == n + 1, 'restored messages plus the one injected trailing close'
    # Disk mirror records only the new close.
    assert len(mirror.logged) == 1, 'Phase 5f mirrors exactly the one injected close'
    assert _extra(mirror.logged[0]).get('function_id') == trailing_id


def _write_subsumed_dangling_log(path, instance_name):
    """Write a log whose dangling call sits BEFORE a compression marker (subsumed region),
    followed by a tail with no open calls. The old whole-conversation close appended a
    placeholder at the end for this subsumed call — a stray the working set can never pair.
    Returns ``(message_count, dangling_function_id)``."""
    dangling_id = 'subsumed-dangling-1'
    messages = [
        {'role': 'user', 'content': 'early work'},
        {'role': 'assistant', 'content': '',
         'function_call': {'name': 'shell_cmd', 'arguments': '{"command":"sleep 999"}'},
         'extra': {'function_id': dangling_id}},
        {'role': 'assistant', 'content': 'carried on without recording a result'},
        {'role': 'user', 'content': '--- CONTEXT COMPRESSED (L1) ---\n'
                                    '<context_summary>earlier work</context_summary>'},
        {'role': 'user', 'content': 'after the marker'},
        {'role': 'assistant', 'content': 'all good'},
    ]
    _write_raw_jsonl(path, instance_name, messages)
    return len(messages), dangling_id


def test_restore_does_not_close_subsumed_dangling_call(pool, tmp_path, monkeypatch):
    """BUG_0475: a dangling call BEFORE the last compression marker is subsumed — the LLM
    working set slices it away, so its close would be an unpaired stray at the conversation
    end (the "Tool execution skipped" phantom re-emitted on every reload). Phase 5f must
    leave it alone; only the active tail needs closing."""
    from agent_cascade.llm.schema import FUNCTION

    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    n, dangling_id = _write_subsumed_dangling_log(tmp_path / 'worker.jsonl', WORKER)
    mirror = _MirrorLogger(tmp_path / 'worker.jsonl')
    pool.instance_loggers[WORKER] = mirror

    env = capture_fleet_snapshot(pool)
    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    conv = pool.instances[WORKER].conversation
    assert len(conv) == n, 'a subsumed dangling call must not gain a close'
    assert not any(_role(m) == FUNCTION and _extra(m).get('function_id') == dangling_id
                   for m in conv), 'no synthetic result for the subsumed call'
    assert mirror.logged == [], 'nothing to mirror for a subsumed call'


def test_phase5f_mirror_round_trips_as_plain_message(pool, tmp_path, monkeypatch):
    """BUG_0475: the mirrored close must NOT carry a per-message ``metadata`` key. The JSONL
    header line is ``{'metadata': {...}}``; every reader treats a record with ``metadata`` as
    that header and drops it, so the close vanished on the next restore and the same call was
    re-closed on every reload. The mirrored record must round-trip as a FUNCTION message."""
    from agent_cascade.pool.session_io import SessionIOMixin

    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    n, func_id = _write_dangling_call_log(tmp_path / 'worker.jsonl', WORKER)
    mirror = _MirrorLogger(tmp_path / 'worker.jsonl')
    pool.instance_loggers[WORKER] = mirror

    env = capture_fleet_snapshot(pool)
    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    assert len(mirror.logged) == 1, 'Phase 5f mirrors the one injected close'
    entry = mirror.logged[0]
    assert 'metadata' not in entry, (
        'a per-message metadata key is read as the JSONL header line -> close is dropped')
    parsed = SessionIOMixin._parse_json_line(json.dumps(entry))
    assert len(parsed['messages']) == 1, 'the mirrored close must round-trip as a message'
    assert _extra(parsed['messages'][0]).get('function_id') == func_id


def test_validate_refuses_same_size_rewritten_prefix(pool, tmp_path, monkeypatch):
    """BUG_0345: a same-size, in-place rewrite of the captured prefix is corruption —
    it is refused by the prefix-hash comparison (size >= offset, so the truncation guard
    does not fire). Distinct from an append (tolerated) and a truncation (size guard)."""
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=4)
    env = capture_fleet_snapshot(pool)
    ref = env.instances[WORKER].log
    assert ref['prefix_sha256'], 'capture must record a prefix hash for a present log'

    log = tmp_path / 'worker.jsonl'
    off = ref['offset']
    raw = log.read_bytes()
    flipped = bytearray(raw)
    i = raw.index(b'"', 0, off)              # an ASCII byte strictly inside the hashed prefix
    flipped[i] ^= 0x01                       # 1-for-1 byte swap: size-invariant, hash-changing
    log.write_bytes(bytes(flipped))
    assert log.stat().st_size == len(raw) == off  # same byte size, different content

    # Fresh-process precondition: production validate() runs in a process whose
    # (path, size, mtime)-keyed digest cache does NOT already hold this exact key, so it
    # takes the sha256 re-hash path — the real corruption catcher. Clearing the module
    # cache here makes the assertion order-independent; the mtime in the cache key already
    # makes a rewrite miss in the real process (write_bytes bumps mtime). We are NOT
    # papering over a defect — we are pinning the validator's contract.
    snapshot._hash_cache.clear()

    reason = snapshot.validate_log_reference(ref)
    assert reason and 'hash mismatch' in reason, f"expected prefix-hash refusal, got {reason!r}"
    with pytest.raises(SnapshotIntegrityError) as exc:
        snapshot.validate_envelope_integrity(env)
    assert WORKER in str(exc.value)


def test_integrity_gate_refuses_missing_log(pool, tmp_path, monkeypatch):
    # nit(ii): the path-missing branch of validate_log_reference (referenced log absent).
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=4)
    env = capture_fleet_snapshot(pool)
    (tmp_path / 'worker.jsonl').unlink()                    # log disappears after capture

    # unit level: validate_log_reference reports the missing path, not a count mismatch.
    reason = snapshot.validate_log_reference(env.instances[WORKER].log)
    assert reason and 'missing' in reason and 'worker.jsonl' in reason

    # gate level: the envelope validator refuses, naming the instance.
    with pytest.raises(SnapshotIntegrityError) as exc:
        snapshot.validate_envelope_integrity(env)
    assert WORKER in str(exc.value) and 'missing' in str(exc.value)


# ── 9.5 KV fail-closed per instance ─────────────────────────────────────────

def _kv_block(name, *, api_base=None, model=None, capable=True, saved=True):
    api_base = CAPABLE_CFG['api_base'] if api_base is None else api_base
    model = CAPABLE_CFG['model'] if model is None else model
    return {'capable': capable, 'saved': saved, 'reason': None, 'label': f'{name}_{KV_TS}',
            'endpoint_cfg': {'api_base': api_base, 'model': model}}


def _armed_inst(name):
    inst = make_instance(name)
    inst._state_label = None
    return inst


def test_kv_verify_arms_on_happy_path(monkeypatch):
    # resolve_held_endpoint is patched to ignore its pool arg, so None is passed.
    monkeypatch.setattr(state_ops, 'resolve_held_endpoint',
                        lambda p, i: {'api_base': CAPABLE_CFG['api_base'], 'model': CAPABLE_CFG['model']})
    inst = _armed_inst(WORKER)
    assert state_ops.verify_and_restore_instance_kv(None, inst, _kv_block(WORKER)) is True
    assert inst._state_label == f'{WORKER}_{KV_TS}'
    assert inst._last_endpoint_config == {'api_base': CAPABLE_CFG['api_base'],
                                          'model': CAPABLE_CFG['model'], 'state_save_enabled': True}


def test_kv_verify_preserves_pre_existing_label(monkeypatch):
    # 9.5(f): the arm guard is "if _state_label is None" — a label already pending
    # (e.g. from an earlier turn) is never clobbered, yet the call still returns True.
    monkeypatch.setattr(state_ops, 'resolve_held_endpoint',
                        lambda p, i: {'api_base': CAPABLE_CFG['api_base'], 'model': CAPABLE_CFG['model']})
    inst = make_instance(WORKER)
    inst._state_label = 'preexisting-label'               # already pending before restore
    assert state_ops.verify_and_restore_instance_kv(None, inst, _kv_block(WORKER)) is True
    assert inst._state_label == 'preexisting-label'        # NOT clobbered
    assert inst._last_endpoint_config == {'api_base': CAPABLE_CFG['api_base'],
                                          'model': CAPABLE_CFG['model'], 'state_save_enabled': True}


def test_kv_verify_fail_closed_cases(monkeypatch):
    # pool arg unused — every resolve_held_endpoint below is patched, so None is passed.
    monkeypatch.setattr(state_ops, 'resolve_held_endpoint',
                        lambda p, i: {'api_base': CAPABLE_CFG['api_base'], 'model': CAPABLE_CFG['model']})

    cases = [
        ('non-dict', 'not-a-dict'),
        ('label-mismatch', _kv_block('someone_else')),
        ('not-capable', _kv_block(WORKER, capable=False)),
        ('not-saved', _kv_block(WORKER, saved=False)),
    ]
    for name, kv in cases:
        inst = _armed_inst(WORKER)
        assert state_ops.verify_and_restore_instance_kv(None, inst, kv) is False, name
        assert inst._state_label is None, name                       # never armed
        assert inst._last_endpoint_config is None, name

    # endpoint moved: resolver says a different endpoint than what was saved
    monkeypatch.setattr(state_ops, 'resolve_held_endpoint',
                        lambda p, i: {'api_base': CAPABLE_CFG['api_base'], 'model': 'm-moved'})
    inst = _armed_inst(WORKER)
    assert state_ops.verify_and_restore_instance_kv(None, inst, _kv_block(WORKER)) is False
    assert inst._state_label is None

    # no held endpoint
    monkeypatch.setattr(state_ops, 'resolve_held_endpoint', lambda p, i: None)
    inst = _armed_inst(WORKER)
    assert state_ops.verify_and_restore_instance_kv(None, inst, _kv_block(WORKER)) is False
    assert inst._state_label is None


def test_unrestorable_kv_does_not_block_rehydration(pool, tmp_path, monkeypatch):
    # Streaming worker, but the resolver reports a MOVED endpoint → KV cannot be armed,
    # yet every instance must still rehydrate (message-only cold start).
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=(WORKER,))
    _write_all(tmp_path, pool, count=3)
    env = capture_fleet_snapshot(pool, kv_saver=_saver)

    def moved_endpoint(p, i):
        if i.instance_name in (WORKER,):
            return {'api_base': CAPABLE_CFG['api_base'], 'model': 'm-moved'}
        return None
    monkeypatch.setattr(state_ops, 'resolve_held_endpoint', moved_endpoint)

    _dismiss(pool)
    restore_fleet_snapshot(pool, env)

    assert set(pool.instances) == FLEET                 # all present
    assert pool.instances[WORKER]._state_label is None  # KV not armed (cold start)
    assert len(pool.instances[WORKER].conversation) == 3


# ── 9.6 no-op when flag off ──────────────────────────────────────────────────

def test_restore_noop_when_flag_off(pool, tmp_path, monkeypatch):
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=(WORKER,))
    _write_all(tmp_path, pool, count=2)
    env = capture_fleet_snapshot(pool, kv_saver=_saver)

    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    before_instances = pool.instances
    before_children = pool.children
    before_stack = pool._execution.active_stack
    before_queues = pool.message_queues

    restore_fleet_snapshot(pool, env)

    # byte-identical off-path: every container is the SAME object, unchanged
    assert pool.instances is before_instances
    assert pool.children is before_children
    assert pool._execution.active_stack is before_stack
    assert pool.message_queues is before_queues
    assert set(pool.instances) == FLEET


# ── 9.7 name collision refused ───────────────────────────────────────────────

def test_name_collision_refused(pool, tmp_path, monkeypatch):
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    env = capture_fleet_snapshot(pool)

    _dismiss(pool)
    colliding = make_instance(WORKER, cfg=None)
    pool.instances[WORKER] = colliding   # a live instance the snapshot would clobber

    with pytest.raises(SnapshotIntegrityError) as exc:
        restore_fleet_snapshot(pool, env)
    assert WORKER in str(exc.value)
    # zero mutation: the collision is caught before any rehydration
    assert pool.instances == {WORKER: colliding}
    assert pool._execution.active_stack == []


# ── stack_state load fail-closed (plan §10.5) ────────────────────────────────

def test_load_stack_state_fail_closed(pool, tmp_path, monkeypatch):
    # BUG_0478: the fail-closed contract moved from load_snapshot_from_disk to the
    # embedded-state loader _envelope_from_stack_state (same validation chain:
    # migrate_envelope version window, then from_dict). Every bad input must raise
    # ValueError. The corrupt-JSON case is pinned via a JSONDecodeError subclass
    # check because json.loads now runs at the CALLER (state arrives as a dict).
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    good = capture_fleet_snapshot(pool).to_dict()

    # (a) out-of-window schema version — migrate_envelope rejects before the reader
    versioned = dict(good)
    versioned['schema_version'] = '99.0.0'
    with pytest.raises(ValueError):
        snapshot._envelope_from_stack_state(versioned)
    # (b) structural damage: instances is not a dict
    instances_bad = dict(good)
    instances_bad['instances'] = 'not-a-dict'
    with pytest.raises(ValueError):
        snapshot._envelope_from_stack_state(instances_bad)
    # (c) structural damage: a required top-level key is missing
    missing_key = dict(good)
    missing_key.pop('snapshot_id')
    with pytest.raises(ValueError):
        snapshot._envelope_from_stack_state(missing_key)
    # (d) empty / non-dict state is refused
    for bad in (None, {}, 'not-a-dict'):
        with pytest.raises(ValueError):
            snapshot._envelope_from_stack_state(bad)
    # (e) a corrupt raw JSON file can no longer even be parsed into a state —
    # the manifest reader surfaces the raw text; json.loads fails closed.
    path = tmp_path / 'bad.json'
    path.write_text('{"schema_version": "1.0.0",,,}', encoding='utf-8')
    with pytest.raises(json.JSONDecodeError):
        json.loads(path.read_text(encoding='utf-8'))


def test_load_refuses_null_or_unknown_state(pool, tmp_path, monkeypatch):
    # Finding #1: a captured ``state`` block whose NAME is null or unknown is refused at
    # LOAD time (ValueError), so restore's strict ``AgentState[...]`` indexing can never
    # surface a raw TypeError mid-mutation. Deep-copy via json round-trip to keep `good`
    # intact across the two cases.
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=2)
    good = capture_fleet_snapshot(pool).to_dict()

    for bad_state in (None, 'NOT_A_STATE'):
        payload = json.loads(json.dumps(good))
        payload['instances'][ROOT]['state']['state'] = bad_state
        with pytest.raises(ValueError):
            snapshot._envelope_from_stack_state(payload)


# ── BUG_0403 boot-restart tail replay (direct _reattach_instance_log seam) ────

def _make_tail_ref(tmp_path, *, base_count=4, tail_count=4, diverge=False):
    """Build an origin log + snapshot ``log_ref`` whose offset is BELOW origin EOF.

    ``base_count`` message lines are captured as the snapshot prefix (offset + hash), then
    ``tail_count`` more lines are appended (append-only growth). Returns
    ``(log_ref, origin_path, live_count)``. When ``diverge`` is set, the captured prefix is
    rewritten in-place (same size) so its hash no longer matches — a compacted/corrupted log.
    """
    origin = tmp_path / 'tail_origin.jsonl'
    write_jsonl(origin, ROOT, base_count)
    log_ref = snapshot._capture_log_reference(str(origin))   # pins offset + prefix_sha256
    with open(origin, 'a', encoding='utf-8') as fh:
        for i in range(tail_count):
            fh.write(json.dumps({'role': 'user' if i % 2 else 'assistant',
                                 'content': f'tail {i}'}) + '\n')
    if diverge:
        off = int(log_ref['offset'])
        raw = origin.read_bytes()
        flipped = bytearray(raw)
        j = raw.index(b'msg', 0, off)        # an ASCII byte strictly inside the hashed prefix
        flipped[j] ^= 0x20                   # same size, different content -> hash mismatch
        origin.write_bytes(bytes(flipped))
    return log_ref, origin, base_count + tail_count


def _reattach_direct(tmp_path, log_ref):
    """Drive the REAL ``_reattach_instance_log`` against a bare instance double.

    Returns ``(restored_count, instance, new_log_path)``. Mirrors
    ``tests/test_stack_sessions_backend._instantiate_root``: a SimpleNamespace double has no
    ``rebuild_conversation``, so wire a list-backed stub the re-attach path can call.
    """
    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    inst.conversation = []
    inst.rebuild_conversation = lambda msgs: setattr(inst, 'conversation', list(msgs))
    p.instances[inst.instance_name] = inst
    count = p._reattach_instance_log(inst, log_ref, snapshot_id='s403')
    new_path = Path(p._logger._loggers[(inst.instance_name, 'orchestrator')].log_path)
    return count, inst, new_path


def test_reattach_replays_tail_to_latest_count(tmp_path):
    """BUG_0403 (a): a log grown past the snapshot offset (append-only growth) makes the
    restored conversation AND the materialised copy carry the tail — the live count, not
    just the periodic-checkpoint prefix. The provenance marker still lands after the tail.
    """
    log_ref, _origin, live_count = _make_tail_ref(tmp_path, base_count=4, tail_count=4)
    assert snapshot.validate_log_reference(log_ref) is None   # append-growth is valid

    count, inst, new_path = _reattach_direct(tmp_path, log_ref)
    assert count == live_count == 8                            # restored count advanced to EOF
    assert len(inst.conversation) == live_count
    body = new_path.read_bytes()
    assert b'tail 3' in body and b'"restored_from"' in body    # tail replayed, marker after it
    # The materialised copy itself now reports the live message count.
    assert snapshot._capture_log_reference(str(new_path))['message_count'] == live_count


def test_reattach_raises_on_diverged_prefix_no_partial_replay(tmp_path):
    """BUG_0403 (b) + BUG_0402 safety: a log whose captured prefix was rewritten (hash
    mismatch) is refused by ``validate_log_reference``, so ``_reattach_instance_log`` raises
    ``SnapshotIntegrityError`` BEFORE any materialisation — no partial tail replay, no new
    logger. Upstream the envelope gate fails open to the legacy full-lineage loader.
    """
    log_ref, _origin, _live = _make_tail_ref(tmp_path, diverge=True)
    snapshot._hash_cache.clear()          # force the sha256 re-hash path (fresh-process gate)

    reason = snapshot.validate_log_reference(log_ref)
    assert reason and 'hash mismatch' in reason, f"expected prefix-hash refusal, got {reason!r}"

    p = PoolDouble(log_dir=tmp_path)
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    inst.conversation = []
    inst.rebuild_conversation = lambda msgs: setattr(inst, 'conversation', list(msgs))
    p.instances[inst.instance_name] = inst

    with pytest.raises(SnapshotIntegrityError):
        p._reattach_instance_log(inst, log_ref, snapshot_id='s403')
    # Refusal happens before mutation: the instance is untouched and no log was materialised.
    assert inst.conversation == []
    assert p._logger._loggers == {}


# ── BUG_0402: compaction-aware retirement (BUG_0478 embedded-state semantics) ──
#
# These cover the compaction false-positive fix: an in-place log rewrite invalidates a
# pinned prefix BY DESIGN, so retire_snapshots_for_log CLEARS the matching embedded
# ``stack_state`` (no quarantine machinery exists any more). The validator gate is left
# untouched and is still pinned by test_validate_refuses_same_size_rewritten_prefix above.


def _rewrite_jsonl(path, meta_instance_name, message_count):
    """Full in-place overwrite of an existing JSONL log (header re-emitted + messages
    replaced) — the byte-level shape of a compaction rewrite. Distinct from the BUG_0345
    raw same-size byte-flip fixture: a compaction rewrites the whole file, so the captured
    prefix_sha256 (and byte offset) go stale.
    """
    lines = [json.dumps({'metadata': {'instance_name': meta_instance_name}})]
    for i in range(message_count):
        role = 'user' if i % 2 else 'assistant'
        lines.append(json.dumps({'role': role, 'content': f'compact {i}'}))
    Path(path).write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _capture_and_embed(pool, tmp_path, monkeypatch):
    """Capture the live fleet and embed it as the ROOT manifest's ``stack_state``.

    Mirrors the production park path (capture + _write_stack_state) without invoking the
    boot scan, so the state is live on disk but not boot-validated.
    Returns ``(env, manifest_path)``.
    """
    env = capture_fleet_snapshot(pool)
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl',
                       stack_state=env.to_dict())
    return env, sessions_dir / 'maine.session.json'


def test_manifest_stack_state_has_no_compression_summary(pool, tmp_path, monkeypatch):
    """BUG_0567 B: _write_stack_state strips compression_summary from the manifest copy ONLY.

    Two independent assertions (each ALONE turns this RED):
      (a) disk copy — the persisted stack_state.instances[*].compression carries NO
          compression_summary key;
      (b) non-mutation / shared-reference guard — the in-memory envelope the caller retains
          STILL carries compression_summary. InstanceSnapshot.to_dict hands back the live
          snapshot's compression dict BY REFERENCE, so a strip that popped in place would
          also corrupt the envelope (and thus the in-process park/activate swap path).
    """
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    pool.instances[ROOT].compression_summary = 'cumulative summary text'
    env = capture_fleet_snapshot(pool)
    # Belt: capture actually carried the summary into the envelope's compression block.
    assert env.instances[ROOT].compression['compression_summary'] == 'cumulative summary text'
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl', stack_state={})

    assert snapshot._write_stack_state(pool, env), \
        '_write_stack_state should have persisted to the seeded root manifest'

    embedded = load_session_file(sessions_dir / 'maine.session.json').stack_state
    assert 'compression_summary' not in embedded['instances'][ROOT]['compression'], \
        'manifest-embedded compression must not carry compression_summary'
    # (b) the caller's envelope is untouched — this is the shared-reference bug catcher.
    assert env.instances[ROOT].compression['compression_summary'] == 'cumulative summary text', \
        'the strip leaked into the caller-retained envelope (shared-reference bug)'


def test_restore_from_manifest_with_legacy_compression_summary(pool):
    """BUG_0567 B fail-soft (old shape): an embedded envelope still carrying the summary
    loads without KeyError and restores the value (B.3 .get read is not a behavior change
    for manifests that still have the key)."""
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    inst.compression_summary = 'legacy summary text'
    snap = snapshot._capture_instance(
        inst, now_wall=1000.0, now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0}, kv_block=None,
        display_name='Maine', birth_stamp='20260101_000000')
    payload = json.loads(json.dumps(snap.to_dict()))
    assert payload['compression']['compression_summary'] == 'legacy summary text'  # non-vacuity
    loaded = snapshot.InstanceSnapshot.from_dict(payload)
    restored = snapshot._instantiate_instance(loaded, pool, 1000.0, 500.0)
    assert restored.compression_summary == 'legacy summary text'


def test_restore_from_stripped_manifest(pool):
    """BUG_0567 B fail-soft (new shape): a manifest written through _manifest_stack_state
    (no compression_summary) loads fine and restores compression_summary is None. Pre-B.3
    this was a KeyError at snapshot.py read-back. Drives the real _instantiate_instance."""
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    inst.compression_summary = 'to be stripped'
    snap = snapshot._capture_instance(
        inst, now_wall=1000.0, now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0}, kv_block=None,
        display_name='Maine', birth_stamp='20260101_000000')
    stripped = snapshot._manifest_stack_state({'instances': {ROOT: snap.to_dict()}})
    assert 'compression_summary' not in stripped['instances'][ROOT]['compression']  # B.1 proof
    # The helper left the source payload's nested block intact (non-mutation).
    assert snap.compression['compression_summary'] == 'to be stripped'
    loaded = snapshot.InstanceSnapshot.from_dict(stripped['instances'][ROOT])
    restored = snapshot._instantiate_instance(loaded, pool, 1000.0, 500.0)
    assert restored.compression_summary is None, \
        'stripped manifest must restore compression_summary=None, not raise'


def test_compaction_log_rewrite_retires_embedded_state(pool, tmp_path, monkeypatch, caplog):
    """BUG_0402 (BUG_0478 semantics): an in-place compaction rewrite makes the captured
    prefix stale BY DESIGN, so retirement must CLEAR the embedded ``stack_state`` —
    nothing is quarantined (that machinery is gone) and the validator gate stays untouched.
    """
    caplog.set_level(logging.INFO, logger='agent_cascade_logger')
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=4)
    env, manifest = _capture_and_embed(pool, tmp_path, monkeypatch)
    assert manifest.exists() and load_session_file(manifest).stack_state

    # Compaction's in-place whole-file rewrite shrinks the log → captured pin goes stale.
    log_path = tmp_path / 'worker.jsonl'
    _rewrite_jsonl(log_path, WORKER, 2)

    # Discriminator: the untouched validator NOW refuses the captured reference, i.e. the
    # embedded state IS stale — so the clear below is retirement, not a lucky pass.
    snapshot._hash_cache.clear()
    assert snapshot.validate_log_reference(env.instances[WORKER].log), \
        'the captured pin must be stale after the rewrite, else the test proves nothing'

    n = snapshot.retire_snapshots_for_log(pool, log_path)
    assert n == 1
    assert load_session_file(manifest).stack_state == {}, 'embedded state must be cleared'
    assert '[STACK_SWAP] retired' in caplog.text
    assert 'quarantine' not in caplog.text.lower()


def test_retire_clears_matching_stack_and_leaves_others(pool, tmp_path, monkeypatch, caplog):
    """BUG_0402 discriminator under single-state semantics: a rewrite clears the stack
    whose embedded state references the log; a DIFFERENT stack's state survives.
    (The old multi-snapshot-per-log version died with the registry — one stack now
    carries exactly one embedded state.)
    """
    caplog.set_level(logging.INFO, logger='agent_cascade_logger')
    make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    _write_all(tmp_path, pool, count=4)
    sessions_dir = point_sessions_dir(monkeypatch, tmp_path / 'sessions')
    env = capture_fleet_snapshot(pool)
    seed_root_manifest(sessions_dir, session_id='maine', instance_name=ROOT,
                       active_log_path=tmp_path / 'maine.jsonl',
                       stack_state=env.to_dict())

    # A second stack whose embedded state references a DIFFERENT log only.
    other_state = json.loads(json.dumps(env.to_dict()))
    other_state['stack_id'] = 'other'
    other_state['snapshot_id'] = 'other-sid'
    for inst in other_state['instances'].values():
        inst['log'] = {'path': str(tmp_path / 'plain.jsonl'),
                       'message_count': 0, 'offset': 0, 'prefix_sha256': ''}
    seed_root_manifest(sessions_dir, session_id='other', instance_name='other',
                       active_log_path=tmp_path / 'other.jsonl',
                       stack_state=other_state)

    n = snapshot.retire_snapshots_for_log(pool, tmp_path / 'worker.jsonl')
    assert n == 1, f'only the matching stack must retire, got {n}'
    assert load_session_file(sessions_dir / 'maine.session.json').stack_state == {}
    assert load_session_file(sessions_dir / 'other.session.json').stack_state, \
        'a stack that does not reference the rewritten log must survive'
    assert '[STACK_SWAP] retired 1' in caplog.text


# ── job-restore state normalization (normalize_states opt-in) ────────────────

def test_restore_normalize_states_overrides_run_states_to_idle(pool, tmp_path, monkeypatch):
    """normalize_states=True (Phase 5e) normalizes every restored live-run state to
    IDLE — including ROOT, which Phase 5d re-blocks to RUNNING (children on the active
    stack), and PLAIN, which Phase 5b turns COMPLETING->RUNNING. normalize_states=False
    (default) keeps the 'Never blanket' contract: ROOT stays RUNNING, PLAIN stays RUNNING
    (from COMPLETING). Without normalization the engine's IDLE->RUNNING guard rejects the
    first run after a job-interruption restore whose park killed every run thread."""
    root, worker, parked, plain = make_fleet(pool, tmp_path, monkeypatch, streaming_names=())
    plain.state = AgentState.COMPLETING       # leaf; no blocking edge -> not re-blocked in 5d
    _write_all(tmp_path, pool, count=2)
    env = capture_fleet_snapshot(pool)

    # Default (runtime-swap contract): captured RUNNING kept verbatim (5b), COMPLETING
    # normalized to RUNNING (5b), and any blocked parent re-blocked to RUNNING (5d). The
    # 5d re-block is only observable in the normalize_states=True branch below (ROOT is
    # also captured RUNNING, so 5b's verbatim rule alone would keep it RUNNING here).
    _dismiss(pool)
    restore_fleet_snapshot(pool, env)
    assert pool.instances[ROOT].state == AgentState.RUNNING          # RUNNING verbatim (5b)
    assert pool.instances[WORKER].state == AgentState.RUNNING        # captured verbatim
    assert pool.instances[PLAIN].state == AgentState.RUNNING         # COMPLETING -> RUNNING (5b)

    # Job-interruption restore: stale live-run states -> IDLE (overriding 5b COMPLETING
    # ->RUNNING), BUT the in-flight chain's BLOCKED PARENT (ROOT — children still on the
    # active stack) is EXCLUDED and stays RUNNING intact so the parked chain is not
    # trashed. WORKER/PARKED/PLAIN are leaves (not blocked parents) so they still
    # normalize to IDLE.
    _dismiss(pool)
    restore_fleet_snapshot(pool, env, normalize_states=True)
    assert pool.instances[ROOT].state == AgentState.RUNNING, \
        f'ROOT (blocked parent) must stay RUNNING intact; got {pool.instances[ROOT].state}'
    for name in (WORKER, PARKED, PLAIN):
        assert pool.instances[name].state == AgentState.IDLE, \
            f'{name} not normalized to IDLE under normalize_states=True'


class TestCadenceAutosave:
    """maybe_autosave_on_cadence: root-agent turn cadence triggers a
    control-plane-only snapshot (kv=None) every SNAPSHOT_CADENCE_TURNS turns.
    Gated by ENABLE_STACK_SWAP + SNAPSHOT_AUTOSAVE_ENABLED + cadence > 0.
    Children are skipped (only the root owns the stack)."""

    def _setup_pool(self, pool, monkeypatch):
        """Give the pool double a get_instance so the cadence gate works."""
        from types import SimpleNamespace
        root_inst = SimpleNamespace(parent_instance=None)
        child_inst = SimpleNamespace(parent_instance=ROOT)
        pool.get_instance = lambda name: {ROOT: root_inst, WORKER: child_inst}.get(name)

    def test_cadence_fires_on_root_at_multiple(self, pool, tmp_path, monkeypatch):
        """At turn == cadence, a snapshot is written (control-plane, kv=None)."""
        self._setup_pool(pool, monkeypatch)
        monkeypatch.setattr(settings, 'SNAPSHOT_CADENCE_TURNS', 5)
        monkeypatch.setattr(settings, 'SNAPSHOT_AUTOSAVE_ENABLED', True)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        calls = []
        monkeypatch.setattr(snapshot, 'snapshot_stack',
                            lambda p, **kw: calls.append(kw))
        snapshot.maybe_autosave_on_cadence(pool, ROOT, 5)
        assert len(calls) == 1
        assert calls[0]['trigger'] == 'cadence'

    def test_cadence_skips_non_multiple(self, pool, tmp_path, monkeypatch):
        """turn not a multiple of cadence -> no snapshot."""
        self._setup_pool(pool, monkeypatch)
        monkeypatch.setattr(settings, 'SNAPSHOT_CADENCE_TURNS', 5)
        monkeypatch.setattr(settings, 'SNAPSHOT_AUTOSAVE_ENABLED', True)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        calls = []
        monkeypatch.setattr(snapshot, 'snapshot_stack',
                            lambda p, **kw: calls.append(kw))
        snapshot.maybe_autosave_on_cadence(pool, ROOT, 3)
        assert len(calls) == 0

    def test_cadence_skips_child_instance(self, pool, tmp_path, monkeypatch):
        """Only the stack root triggers; children are no-ops."""
        self._setup_pool(pool, monkeypatch)
        monkeypatch.setattr(settings, 'SNAPSHOT_CADENCE_TURNS', 5)
        monkeypatch.setattr(settings, 'SNAPSHOT_AUTOSAVE_ENABLED', True)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        calls = []
        monkeypatch.setattr(snapshot, 'snapshot_stack',
                            lambda p, **kw: calls.append(kw))
        snapshot.maybe_autosave_on_cadence(pool, WORKER, 5)
        assert len(calls) == 0

    def test_cadence_noop_when_autosave_disabled(self, pool, tmp_path, monkeypatch):
        """SNAPSHOT_AUTOSAVE_ENABLED=False -> no snapshot even at cadence."""
        self._setup_pool(pool, monkeypatch)
        monkeypatch.setattr(settings, 'SNAPSHOT_CADENCE_TURNS', 5)
        monkeypatch.setattr(settings, 'SNAPSHOT_AUTOSAVE_ENABLED', False)
        monkeypatch.setattr(settings, 'ENABLE_STACK_SWAP', True)
        calls = []
        monkeypatch.setattr(snapshot, 'snapshot_stack',
                            lambda p, **kw: calls.append(kw))
        snapshot.maybe_autosave_on_cadence(pool, ROOT, 5)
        assert len(calls) == 0


def test_every_captured_field_key_is_read_back_at_restore(pool, monkeypatch):
    """Mirror-pair guard: the hand-maintained _capture_instance <->
    _instantiate_instance pair must stay in lock-step.

    Independent nets (each one ALONE turns this RED):
      (a) schema pin     — each capture block's key set equals _CAPTURED_SCHEMA in
                           BOTH directions (a dropped or renamed capture key fails).
      (b) read-back      — _instantiate_instance runs on a REAL capture and returns an
                           AgentInstance without KeyError (a capture-side rename that a
                           restore still indexes under the old name fires a KeyError).
      (d) no silent drop — the union of _INSTANTIATE_READ_KEYS and _DEFERRED_KEYS is an
                           EXACT partition of every captured 'block.key', and the two
                           sets are disjoint. A new capture key that is neither read
                           back nor deferred fails this.
      (e) flat QPL pin   — BUG_0483 §9.1: the two FLAT freeze fields
                           (park_state/pending_op_ledger, no 'block.' structure) are
                           value-validated, survive the to_dict/from_dict round-trip,
                           re-bind onto the inst._park_state carrier when the gate is
                           ON, and are OMITTED from to_dict when it is OFF
                           (byte-identical flag-off envelope).

    log and kv are passed into _capture_instance as arguments and carried through
    verbatim; they are not blocks the capture body builds, so they are excluded from
    _CAPTURED_SCHEMA on purpose.
    """
    inst = make_instance(ROOT, agent_class='orchestrator', cfg=None)
    snap = snapshot._capture_instance(
        inst,
        now_wall=1000.0,
        now_mono=500.0,
        log_ref={'path': 'x.jsonl', 'message_count': 0},  # manifest entry, not a built block
        kv_block=None,                                    # non-streaming; not a built block
        display_name='Maine',
        birth_stamp='20260101_000000',
    )
    assert isinstance(snap, snapshot.InstanceSnapshot)

    # (a) schema pin — exact match per block, both directions.
    for block, expected_keys in _CAPTURED_SCHEMA.items():
        live_keys = set(getattr(snap, block).keys())
        assert live_keys == expected_keys, (
            f'{block}: missing={sorted(expected_keys - live_keys)} '
            f'extra={sorted(live_keys - expected_keys)}'
        )

    # (b) read-back smoke — proves every key _instantiate_instance indexes is present.
    from agent_cascade.agent_instance import AgentInstance
    restored = snapshot._instantiate_instance(snap, pool, 1000.0, 500.0)
    assert isinstance(restored, AgentInstance)
    assert restored.instance_name == ROOT

    # (d) no silent drop — every captured 'block.key' is read OR deferred.
    all_captured = {
        f'{block}.{key}'
        for block in _CAPTURED_SCHEMA
        for key in getattr(snap, block)
    }
    deferred = set(_DEFERRED_KEYS)
    assert not (_INSTANTIATE_READ_KEYS & deferred), \
        'a captured key cannot be both read back and deferred'
    accounted = _INSTANTIATE_READ_KEYS | deferred
    assert all_captured == accounted, (
        f'unaccounted captured keys={sorted(all_captured - accounted)}; '
        f'stale read/deferred entries={sorted(accounted - all_captured)}'
    )

    # (e) flat QPL pin (BUG_0483 §9.1) — the two flat freeze fields.
    assert snap.park_state in (snapshot.ParkState.IDLE_PARKED.value,
                               snapshot.ParkState.REISSUE.value)
    assert isinstance(snap.pending_op_ledger, list)
    rebound = snapshot.InstanceSnapshot.from_dict(json.loads(json.dumps(snap.to_dict())))
    assert rebound.park_state == snap.park_state
    assert rebound.pending_op_ledger == snap.pending_op_ledger
    # Gate ON (autouse _enable_swap + PARK_EXACT_PRESERVATION default): the durable
    # park_state re-binds onto the live instance carrier read at (b).
    assert getattr(restored, '_park_state', None) == snap.park_state
    # Gate OFF: to_dict omits BOTH freeze fields — the byte-identical legacy payload.
    monkeypatch.setattr(settings, 'PARK_EXACT_PRESERVATION', False)
    raw_off = snap.to_dict()
    assert 'park_state' not in raw_off and 'pending_op_ledger' not in raw_off
