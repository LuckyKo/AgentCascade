"""Regression tests for BUG_0437 — ephemeral "ghost" replies to WebUI slash commands.

Feature: typing ``/help`` (or ``/models``) in the WebUI chat box must produce an ephemeral
reply that renders as a faded ``ghost_message`` bubble and is **never** added to
``instance.conversation`` — so it is never written to the JSONL agent log, never restored
on refresh, and never reaches the LLM.

The load-bearing invariant is the *early return* in ``WsMessageHandler.handle_message``:
it must fire **before** the ``_is_generating()`` enqueue (separate path) and before any
``enqueue_message`` / ``_start_gen_thread`` call, so the command never enters the
conversation whether or not a generation is already running.

All tests are self-contained: no LLM, API server, or network required.
"""

import threading

from types import SimpleNamespace
from unittest.mock import patch

from agent_cascade.ws_handlers import WsMessageHandler, WsEnvelope, MsgType

INSTANCE = 'Maine'

# The ghost frame's wire keys — asserted against the literal values app.js reads
# (data.type / data.instance_name / data.message), so a backend key change that
# silently desyncs the frontend 'case' handler is caught here, not just in review.
TYPE_KEY, INSTANCE_KEY, MESSAGE_KEY = 'type', 'instance_name', 'message'


def _drive(coro):
    """Drive an await-only coroutine to completion — no event loop, no sockets.

    handle_message's command path awaits only the test's in-process fake
    broadcast_fn, which returns immediately and never yields on a real Future.
    So a bare coroutine drive is correct here, and it sidesteps the Windows
    ProactorEventLoop self-pipe socket that asyncio.run allocates — which fails
    intermittently on this host under concurrent-test load with WinError 10055.
    """
    while True:
        try:
            coro.send(None)
        except StopIteration as exc:
            return exc.value


def test_envelope_keys_match_wire_literals():
    """Guard: the WsEnvelope constants the handler emits are the literals the UI expects."""
    assert (WsEnvelope.TYPE, WsEnvelope.INSTANCE_NAME, WsEnvelope.MESSAGE) == (
        TYPE_KEY, INSTANCE_KEY, MESSAGE_KEY)
    assert MsgType.GHOST_MESSAGE == 'ghost_message'



# ──────────────────────────────────────────────
# Helpers / fakes
# ──────────────────────────────────────────────


class _FakeInstance:
    """Minimal stand-in for an AgentPool instance — just enough to assert it is untouched."""

    def __init__(self, conversation):
        self._compression_lock = threading.Lock()
        self.conversation = list(conversation)


class _FakePool:
    """Pool that records every enqueue attempt and exposes an optional api_router."""

    def __init__(self, instance, endpoints=None):
        self._inst = instance
        self.enqueued = []  # list of (instance_name, content)
        self.rollbacks = []  # list of (instance_name, pop_count) — the requested (clamped) N
        self.instance_state = {INSTANCE: {'messages': []}}
        # endpoints=None → no router → /models reports "No models configured".
        # endpoints=list   → router whose to_dict() returns those endpoint dicts.
        self.api_router = None if endpoints is None else _FakeRouter(endpoints)

    def get_instance(self, name):
        return self._inst

    def enqueue_message(self, name, content):
        # A ghost command MUST NEVER reach here — the early return is the whole point.
        self.enqueued.append((name, content))

    def surgical_rollback(self, name, pop_count, reason=None):
        """Mirror _rollback_instance: record the requested N, trim to the keep_at_least
        floor, and return the number ACTUALLY removed (0 = no-op).

        The recorded pop_count is the CLAMPED request (before the floor is applied),
        which is what the count/arg-parsing tests assert. The trim honours the
        SYSTEM+first-USER floor (keep_at_least=2) so the no-op-at-floor and
        trim-then-continue paths are exercised for real, not vacuously.
        """
        self.rollbacks.append((name, pop_count))
        conv = self._inst.conversation
        current_len = len(conv)
        keep_at_least = 2  # SYSTEM + first USER floor (cf. _rollback_instance)
        new_len = max(keep_at_least, current_len - pop_count)
        new_len = min(new_len, current_len)
        if new_len >= current_len:
            return 0
        del conv[new_len:]
        return current_len - new_len

    def get_logger(self, name, agent_class=None):
        return None


class _FakeRouter:
    """Tiny router exposing only to_dict(), matching APIRouter's serialization shape."""

    def __init__(self, endpoints):
        self._endpoints = endpoints

    def to_dict(self):
        return {'endpoints': self._endpoints, 'agent_priorities': {}}


def _make_handler(endpoints=None):
    """Build a WsMessageHandler with recording broadcast_fn + enqueue/thread spies.

    Returns (handler, pool, instance, broadcasts, started).
    """
    instance = _FakeInstance([{'role': 'system', 'content': 'you are a helpful agent'}])
    pool = _FakePool(instance, endpoints=endpoints)
    broadcasts = []
    started = []

    async def _record(payload):
        broadcasts.append(payload)

    handler = WsMessageHandler(
        session={'session_name': INSTANCE},
        agent_pool=pool,
        agents=[],
        send_queue=None,
        broadcast_fn=_record,
        build_state_fn=lambda *a, **k: {},
        start_gen_fn=None,
        session_lock=threading.Lock(),
        app=None,
    )
    # Spy on the generation-thread launch; handle_message must never call this for a command.
    handler._start_gen_thread = lambda *a, **k: started.append((a, k))
    return handler, pool, instance, broadcasts, started


def _last_ghost(broadcasts):
    """Return the single ghost_message frame (asserts there is exactly one ghost frame)."""
    ghosts = [b for b in broadcasts if b.get(TYPE_KEY) == MsgType.GHOST_MESSAGE]
    assert len(ghosts) == 1, f"expected exactly 1 ghost frame, got {broadcasts}"
    return ghosts[0]


# ──────────────────────────────────────────────
# Tests — load-bearing: command emits ghost, never persists
# ──────────────────────────────────────────────


def test_help_idle_emits_ghost_and_never_persists():
    """/help while IDLE → one ghost_message frame; no enqueue, no gen thread, conversation intact."""
    handler, pool, instance, broadcasts, started = _make_handler()

    _drive(handler.handle_message({'text': '/help', 'target_agent': INSTANCE}))

    ghost = _last_ghost(broadcasts)
    assert ghost[TYPE_KEY] == MsgType.GHOST_MESSAGE == 'ghost_message'
    assert ghost['instance_name'] == INSTANCE
    msg = ghost['message']
    # The help text must list every registered command, sourced from the same registry.
    for cmd, _desc, _b in WsMessageHandler._UI_COMMANDS:
        assert cmd in msg, f"help text missing {cmd!r}: {msg!r}"

    # Load-bearing invariant: nothing was persisted, nothing was generated.
    assert pool.enqueued == []
    assert started == []
    assert len(instance.conversation) == 1  # command text never appended


def test_help_generating_emits_ghost_and_never_persists():
    """/help WHILE GENERATING → still intercepted (no enqueue in the _is_generating branch).

    This is the leak the reviewer flagged: the generating path enqueues at handle_message's
    ``if self._is_generating():`` block. The intercept must return *before* that block.
    """
    handler, pool, instance, broadcasts, started = _make_handler()
    handler.session['generating'] = True

    _drive(handler.handle_message({'text': '/help', 'target_agent': INSTANCE}))

    _last_ghost(broadcasts)
    assert pool.enqueued == [], '/help enqueued during generation — ghost would be persisted'
    assert started == []
    assert len(instance.conversation) == 1


def test_models_emits_ghost_with_endpoint_list():
    """/models → one ghost_message frame listing configured endpoints, nothing persisted."""
    endpoints = [
        {'name': 'Local', 'model': 'qwen3', 'api_base': 'http://localhost:8080/v1', 'enabled': True},
        {'name': 'Remote', 'model': 'gpt', 'api_base': '', 'enabled': False},
    ]
    handler, pool, instance, broadcasts, started = _make_handler(endpoints=endpoints)

    _drive(handler.handle_message({'text': '/models', 'target_agent': INSTANCE}))

    ghost = _last_ghost(broadcasts)
    assert ghost[TYPE_KEY] == MsgType.GHOST_MESSAGE
    assert ghost['instance_name'] == INSTANCE
    assert 'Local' in ghost['message'] and 'qwen3' in ghost['message']
    assert 'Remote' in ghost['message'] and 'disabled' in ghost['message']
    assert pool.enqueued == []
    assert started == []
    assert len(instance.conversation) == 1


def test_models_no_router_reports_none():
    """/models with no configured router reports a clean empty state, not a crash or blank."""
    handler, pool, _instance, broadcasts, _started = _make_handler(endpoints=None)

    _drive(handler.handle_message({'text': '/models', 'target_agent': INSTANCE}))

    ghost = _last_ghost(broadcasts)
    assert ghost['message'] == 'No models configured.'


def test_non_command_is_not_intercepted():
    """The gate is strictly the command registry: ordinary text must NOT produce a ghost."""
    handler, _pool, _instance, _broadcasts, _started = _make_handler()

    for text in ['hello there', 'please help me', '/notarealcommand']:
        reply = handler._ui_command_reply(text)
        assert reply is None, f"non-command {text!r} was intercepted as {reply!r}"

    # Trailing args must still route (only the leading token is matched), case-insensitively.
    assert handler._ui_command_reply('/HELP please') is not None
    assert handler._ui_command_reply('/models') is not None


# ──────────────────────────────────────────────
# Tests — /quick ghost command (trigger a quick job)
# ──────────────────────────────────────────────


def test_quick_is_registered_and_listed_in_help():
    """The /quick entry must exist, name the real builder, and appear in /help output."""
    commands = {cmd: builder for cmd, _desc, builder in WsMessageHandler._UI_COMMANDS}
    assert '/quick' in commands, f"/quick not registered: {commands}"
    assert commands['/quick'] == '_ui_cmd_quick'
    # /help renders straight from the registry, so the new command shows automatically.
    handler, *_ = _make_handler()
    assert '/quick' in handler._ui_cmd_help('')


def test_ui_command_reply_forwards_args_to_builder():
    """_ui_command_reply must hand everything after the command token to the builder."""
    handler, *_ = _make_handler()
    captured = []

    def _spy(args=''):
        captured.append(args)
        return 'sentinel'

    handler._ui_cmd_models = _spy  # instance override — builder is called via getattr
    assert handler._ui_command_reply('/models low whats 9+10') == 'sentinel'
    assert handler._ui_command_reply('/models') == 'sentinel'
    # Bare command yields an empty args string; trailing text is passed verbatim.
    assert captured == ['low whats 9+10', '']


def test_ui_cmd_quick_no_args_returns_usage():
    """Bare /quick (and whitespace-only args) returns usage, never triggers a job."""
    handler, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job') as mock_tj:
        for raw in ['', '   ']:
            reply = handler._ui_cmd_quick(raw)
            assert 'Usage:' in reply, f"expected usage for {raw!r}, got {reply!r}"
        assert not mock_tj.called


def test_ui_cmd_quick_text_triggers_job(monkeypatch):
    """A plain text payload is stacked with effort=None (the job's own default)."""
    from agent_cascade.job_registry import BUILTIN_QUICK_JOB_ID
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job', return_value=1) as mock_tj:
        reply = handler._ui_cmd_quick('whats 9+10')
    mock_tj.assert_called_once()
    pos, kw = mock_tj.call_args
    assert pos[0] is pool
    assert pos[1] == BUILTIN_QUICK_JOB_ID
    assert pos[2] == {'text': 'whats 9+10'}
    assert kw.get('effort') is None
    assert 'Quick job queued' in reply and 'whats 9+10' in reply


def test_ui_cmd_quick_effort_prefix_is_parsed(monkeypatch):
    """A leading low|medium|high|ultra notch is stripped from the text and forwarded."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job', return_value=1) as mock_tj:
        reply = handler._ui_cmd_quick('HIGH write a haiku')
    pos, kw = mock_tj.call_args
    assert kw.get('effort') == 'high'
    assert pos[2] == {'text': 'write a haiku'}
    assert 'effort=high' in reply


def test_ui_cmd_quick_single_word_is_text_not_effort(monkeypatch):
    """Matching the Telegram parser: /quick low alone is the text, not a notch (no text follows)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job', return_value=1) as mock_tj:
        handler._ui_cmd_quick('low')
    pos, kw = mock_tj.call_args
    assert pos[2] == {'text': 'low'}
    assert kw.get('effort') is None


def test_ui_cmd_quick_job_not_found(monkeypatch):
    """trigger_job rejecting an unknown/disabled job surfaces a friendly error, not a crash."""
    from agent_cascade.job_driver import JobNotFound
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job',
               side_effect=JobNotFound("job 'quick' not found or disabled")):
        reply = handler._ui_cmd_quick('hi')
    assert 'not available' in reply


def test_ui_cmd_quick_stack_full(monkeypatch):
    """A full trigger stack returns a back-off message instead of raising."""
    from agent_cascade.job_driver import JobStackFull
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job',
               side_effect=JobStackFull('job stack full (depth 8)')):
        reply = handler._ui_cmd_quick('hi')
    assert 'full' in reply


def test_ui_cmd_quick_swap_disabled_skips_trigger(monkeypatch):
    """With swap off the command must not reach trigger_job (the gate owns it, like REST)."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)
    handler, *_ = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job') as mock_tj:
        reply = handler._ui_cmd_quick('hi')
    assert not mock_tj.called, 'triggered a job with stack swap disabled'
    assert 'stack swap' in reply.lower()


def test_ui_cmd_quick_no_pool(monkeypatch):
    """A missing pool is reported cleanly rather than triggering a crash."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, *_ = _make_handler()
    handler.agent_pool = None
    reply = handler._ui_cmd_quick('hi')
    assert 'no agent pool' in reply.lower()


def test_quick_emits_ghost_and_never_persists(monkeypatch):
    """/quick via handle_message → one ghost frame, no enqueue, no gen thread, conversation intact.

    This pins the load-bearing early-return invariant for the new command: the trigger
    seam must sit on the ghost path, never on the conversation/enqueue path.
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, instance, broadcasts, started = _make_handler()
    with patch('agent_cascade.job_driver.trigger_job', return_value=1):
        _drive(handler.handle_message({'text': '/quick whats 9+10', 'target_agent': INSTANCE}))

    ghost = _last_ghost(broadcasts)
    assert ghost[TYPE_KEY] == MsgType.GHOST_MESSAGE == 'ghost_message'
    assert ghost[INSTANCE_KEY] == INSTANCE
    assert 'Quick job queued' in ghost[MESSAGE_KEY]
    # Nothing persisted, nothing generated — the command never reaches the conversation.
    assert pool.enqueued == []
    assert started == []
    assert len(instance.conversation) == 1


# ──────────────────────────────────────────────────────────────────────────────
# on_complete wiring (the completion-push path added for the /quick UI notification).
# The bare-ghost tests above fire with trigger_job mocked and no running loop; these pin
# the parts that only exist once the callback is real: attaching it under a loop, omitting
# it off the loop, and the callback body re-syncing the session and pushing the result.
# ──────────────────────────────────────────────────────────────────────────────


def test_ui_cmd_quick_attaches_on_complete_under_running_loop(monkeypatch):
    """Under a running event loop _ui_cmd_quick hands trigger_job a non-None on_complete."""
    import asyncio
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, *_ = _make_handler()
    captured = {}

    def _fake_trigger(pool_, job_id, payload, ui_cfg=None, effort=None, on_complete=None):
        captured['on_complete'] = on_complete
        captured['effort'] = effort
        return 1

    with patch('agent_cascade.job_driver.trigger_job', side_effect=_fake_trigger):
        async def _run():
            return handler._ui_cmd_quick('low hi')
        asyncio.run(_run())

    assert captured['on_complete'] is not None, 'no callback attached despite a running loop'
    assert captured['effort'] == 'low'


def test_ui_cmd_quick_omits_on_complete_without_running_loop(monkeypatch):
    """Off the loop (plain unit-test drive) it passes on_complete=None and never crashes."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, *_ = _make_handler()
    captured = {}

    def _fake_trigger(pool_, job_id, payload, ui_cfg=None, effort=None, on_complete=None):
        captured['on_complete'] = on_complete
        return 1

    with patch('agent_cascade.job_driver.trigger_job', side_effect=_fake_trigger):
        reply = handler._ui_cmd_quick('hi')  # no running loop here
    assert captured['on_complete'] is None, 'attached a callback with no loop to push onto'
    assert 'Quick job queued' in reply


def _capture_scheduled_push(monkeypatch, handler):
    """Swap run_coroutine_threadsafe for a recorder and stub the state refresh.

    Returns (scheduled_coros, refreshes). The push is driven manually by the caller with
    _drive so the re-sync/ghost/refresh logic runs without a live event loop.
    """
    import agent_cascade.ws_handlers as ws_handlers
    scheduled = []
    monkeypatch.setattr(ws_handlers.asyncio, 'run_coroutine_threadsafe',
                        lambda coro, loop: scheduled.append(coro))
    refreshes = []

    async def _fake_refresh(data):
        refreshes.append(data)
    handler.handle_request_state = _fake_refresh
    return scheduled, refreshes


def test_quick_on_complete_resyncs_pushes_ghost_and_refreshes(monkeypatch):
    """The completion callback re-syncs session_name, broadcasts a ghost, refreshes state."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, instance, broadcasts, _ = _make_handler()
    pool.instances = {INSTANCE: instance}            # restored main is back in the pool
    handler.session['session_name'] = 'StaleRoot'    # UI had fallen back to root

    scheduled, refreshes = _capture_scheduled_push(monkeypatch, handler)
    cb = handler._make_quick_on_complete(loop=object())
    cb({'status': 'ok', 'output': 'the answer', 'main_stack_root': INSTANCE})

    assert len(scheduled) == 1
    _drive(scheduled[0])
    # The two user-visible symptoms are both fixed: no root fallback, result is shown.
    assert handler.session['session_name'] == INSTANCE
    ghost = _last_ghost(broadcasts)
    assert ghost[MESSAGE_KEY] == '✅ Quick job done: the answer'
    assert ghost[INSTANCE_KEY] == INSTANCE
    assert refreshes == [{WsEnvelope.INSTANCE: INSTANCE}]


def test_quick_on_complete_error_status_skips_resync(monkeypatch):
    """An errored job with no main_stack_root leaves session_name untouched."""
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, instance, broadcasts, _ = _make_handler()
    pool.instances = {INSTANCE: instance}
    handler.session['session_name'] = INSTANCE

    scheduled, _refreshes = _capture_scheduled_push(monkeypatch, handler)
    cb = handler._make_quick_on_complete(loop=object())
    cb({'status': 'error', 'job_id': 'quick'})  # no main_stack_root, no output
    _drive(scheduled[0])

    assert handler.session['session_name'] == INSTANCE  # nothing to re-sync to
    ghost = _last_ghost(broadcasts)
    assert ghost[MESSAGE_KEY] == '⚠️ Quick job error'


def test_quick_on_complete_swallows_internal_fault(monkeypatch):
    """A callback whose push setup faults must not raise into the job worker."""
    import agent_cascade.ws_handlers as ws_handlers
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, *_ = _make_handler()

    def _boom(coro, loop):
        raise RuntimeError('loop gone away')
    monkeypatch.setattr(ws_handlers.asyncio, 'run_coroutine_threadsafe', _boom)

    cb = handler._make_quick_on_complete(loop=object())
    cb({'status': 'ok', 'output': 'x', 'main_stack_root': INSTANCE})  # must not raise


def test_quick_on_complete_keeps_child_session_after_restore(monkeypatch):
    """A still-valid child session_name must NOT be downgraded to the stack root.

    The stack root surfaced by run_job is a FALLBACK routing identity. When the user's
    session survived the swap-back and is still a live instance, re-pointing it to the
    root is a pure downgrade — the guard must leave it untouched.

    UNIT layer: exercises the ``_make_quick_on_complete`` closure in isolation with a
    fake pool. The E2E twin ``test_run_job_quick_on_complete_keeps_child_session_e2e``
    (test_job_e2e_nested.py) drives the real ``run_job`` park→restore flow and fires
    the same callback against the REAL restored ``pool.instances``.
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, instance, broadcasts, _ = _make_handler()
    child_inst = _FakeInstance([])
    pool.instances = {'root': instance, 'child': child_inst}
    handler.session['session_name'] = 'child'       # user's session survived restore

    scheduled, refreshes = _capture_scheduled_push(monkeypatch, handler)
    cb = handler._make_quick_on_complete(loop=object())
    cb({'status': 'ok', 'output': 'done', 'main_stack_root': 'root'})
    _drive(scheduled[0])

    # Root is only a fallback: the live child wins, ghost and refresh address the child.
    assert handler.session['session_name'] == 'child'
    ghost = _last_ghost(broadcasts)
    assert ghost[INSTANCE_KEY] == 'child'
    assert refreshes == [{WsEnvelope.INSTANCE: 'child'}]


def test_quick_on_complete_falls_back_to_root_when_session_gone(monkeypatch):
    """When session_name is no longer a live pool instance, fall back to the stack root.

    UNIT layer: companion to ``test_quick_on_complete_keeps_child_session_after_restore``
    above. E2E twin: ``test_run_job_quick_on_complete_falls_back_to_root_e2e``
    (test_job_e2e_nested.py).
    """
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', True)
    handler, pool, instance, broadcasts, _ = _make_handler()
    pool.instances = {'root': instance}
    handler.session['session_name'] = 'gone-instance'   # vanished from the pool

    scheduled, refreshes = _capture_scheduled_push(monkeypatch, handler)
    cb = handler._make_quick_on_complete(loop=object())
    cb({'status': 'ok', 'output': 'done', 'main_stack_root': 'root'})
    _drive(scheduled[0])

    # The guard re-points to the root exactly because the current target is dead.
    assert handler.session['session_name'] == 'root'
    ghost = _last_ghost(broadcasts)
    assert ghost[INSTANCE_KEY] == 'root'
    assert refreshes == [{WsEnvelope.INSTANCE: 'root'}]


# ──────────────────────────────────────────────
# Tests — BUG_0466: ephemeral WebUI /rewind ghost command
# ──────────────────────────────────────────────
# /rewind is an ephemeral ghost command (stop → trim last N → continue) on a token
# DISJOINT from the in-band /rollback. These tests reuse the BUG_0437 fixtures.


def test_rewind_registered_and_listed_in_help():
    """/rewind is in the registry, routes to _ui_cmd_rewind, and auto-lists in /help."""
    entry = next((e for e in WsMessageHandler._UI_COMMANDS if e[0] == '/rewind'), None)
    assert entry is not None, '/rewind not registered in _UI_COMMANDS'
    assert entry[2] == '_ui_cmd_rewind', f'/rewind routes to {entry[2]!r}, not _ui_cmd_rewind'
    assert hasattr(WsMessageHandler, '_ui_cmd_rewind'), 'builder method missing'
    handler, *_ = _make_handler()
    assert '/rewind' in handler._ui_cmd_help(''), 'help text missing /rewind (registry drift)'


def test_rewind_is_disjoint_from_inband_rollback():
    """The WS registry never hijacks in-band /rollback, and /rewind never appears there."""
    tokens = {cmd for cmd, _desc, _b in WsMessageHandler._UI_COMMANDS}
    assert '/rollback' not in tokens, 'in-band /rollback must not be shadowed by the WS registry'
    import inspect
    import agent_cascade.compression.handler as ch
    assert '/rewind' not in inspect.getsource(ch), \
        'ghost token leaked into the in-band /rollback source — the two paths must stay disjoint'


def test_ui_command_reply_routes_rewind_to_builder():
    """_ui_command_reply dispatches /rewind to the builder and forwards args verbatim."""
    handler, *_ = _make_handler()
    calls = []

    def _spy(args=''):
        calls.append(args)
        return 'SENTINEL'
    handler._ui_cmd_rewind = _spy

    assert handler._ui_command_reply('/rewind') == 'SENTINEL'
    assert calls == [''], 'bare /rewind must forward empty args'
    assert handler._ui_command_reply('/rewind 3') == 'SENTINEL'
    assert calls == ['', '3'], 'trailing count must be forwarded verbatim as the args string'


def test_rewind_idle_emits_single_ghost_and_never_persists():
    """Idle /rewind → exactly one ghost_message frame; nothing enqueued or persisted."""
    handler, pool, instance, broadcasts, _started = _make_handler()

    _drive(handler.handle_message({'text': '/rewind', 'target_agent': INSTANCE}))

    ghost = _last_ghost(broadcasts)
    assert ghost[TYPE_KEY] == MsgType.GHOST_MESSAGE == 'ghost_message'
    assert ghost[INSTANCE_KEY] == INSTANCE
    assert ghost[MESSAGE_KEY]
    # Load-bearing: the early return keeps the command out of the conversation entirely.
    assert pool.enqueued == [], '/rewind enqueued — the ghost early return was bypassed'
    assert len(instance.conversation) == 1  # command text never appended
    assert all('/rewind' not in str(m.get('content', '')) for m in instance.conversation)


def test_rewind_generating_still_intercepted_and_never_persists(monkeypatch):
    """While GENERATING, /rewind is still intercepted before the enqueue branch.

    The real do_stop performs heavy pool teardown the _FakePool is not built for, so it
    is neutralized here to isolate the load-bearing invariant: the handle_message early
    return fires BEFORE the _is_generating() enqueue even mid-generation. The real stop
    teardown is covered by handle_stop's own regression tests (BUG_0438).
    """
    monkeypatch.setattr(WsMessageHandler, 'do_stop', lambda *a, **k: None)
    handler, pool, instance, broadcasts, _started = _make_handler()
    handler.session['generating'] = True

    _drive(handler.handle_message({'text': '/rewind', 'target_agent': INSTANCE}))

    _last_ghost(broadcasts)
    assert pool.enqueued == [], '/rewind enqueued during generation — the leak invariant broke'
    assert len(instance.conversation) == 1


def _seed_5_msg(instance):
    instance.conversation = [
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'u1'},
        {'role': 'assistant', 'content': 'a1'},
        {'role': 'user', 'content': 'u2'},
        {'role': 'assistant', 'content': 'a2'},
    ]


def test_rewind_trims_then_continues_with_trimmed_stack():
    """/rewind 2 → surgical_rollback(INSTANCE, 2); continue uses the POST-TRIM stack."""
    handler, pool, instance, _broadcasts, started = _make_handler()
    _seed_5_msg(instance)  # 5 messages

    _drive(handler.handle_message({'text': '/rewind 2', 'target_agent': INSTANCE}))

    assert pool.rollbacks == [(INSTANCE, 2)], 'surgical_rollback not called with the requested N'
    assert len(started) == 1, 'continue (_start_gen_thread) must run exactly once'
    _args, kwargs = started[0]
    history = kwargs.get('history_copy')
    assert history is not None, '_start_gen_thread must be handed the trimmed history_copy'
    assert len(history) == 3, f'continue must use the post-trim stack (5-2=3), got {len(history)}'
    assert kwargs.get('instance_name') == INSTANCE


def test_rewind_reply_reflects_removed_count():
    """A real 2-entry trim reports the ACTUAL removed count in the ghost reply."""
    handler, _pool, instance, broadcasts, _started = _make_handler()
    _seed_5_msg(instance)  # 5 messages, /rewind 2 removes exactly 2

    _drive(handler.handle_message({'text': '/rewind 2', 'target_agent': INSTANCE}))

    ghost = _last_ghost(broadcasts)
    assert '2 messages' in ghost[MESSAGE_KEY], f'reply must reflect actual removed count: {ghost}'


def test_rewind_schedules_generating_broadcast_under_running_loop(monkeypatch):
    """On a running loop the builder schedules a _broadcast(generating=True) push.

    Non-vacuous: driving the recorded coro issues a real STATE broadcast, proving the
    push was actually scheduled (not silently dropped).
    """
    import asyncio
    import agent_cascade.ws_handlers as ws_handlers
    handler, _pool, instance, broadcasts, _started = _make_handler()
    instance.conversation = [  # 3 msgs → /rewind 1 removes exactly 1 (floor 2)
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'u1'},
        {'role': 'assistant', 'content': 'a1'},
    ]

    scheduled = []
    monkeypatch.setattr(ws_handlers.asyncio, 'run_coroutine_threadsafe',
                        lambda coro, loop: scheduled.append(coro))

    # Replace _broadcast with a drivable async (no real run_in_executor) so the recorded
    # push can be driven off-loop and still emit a STATE broadcast.
    async def _fake_broadcast(generating=None, ws_type=MsgType.STATE):
        broadcasts.append({TYPE_KEY: ws_type, 'generating': generating})
    handler._broadcast = _fake_broadcast

    async def _run():
        return handler._ui_cmd_rewind('1')
    reply = asyncio.run(_run())

    assert len(scheduled) == 1, 'generating=True push was not scheduled despite a running loop'
    _drive(scheduled[0])
    state = [b for b in broadcasts if b.get(TYPE_KEY) == MsgType.STATE]
    assert state and state[-1]['generating'] is True, 'scheduled coro did not push generating=True'
    assert '1 message' in reply


def test_rewind_off_loop_schedules_nothing_and_does_not_crash(monkeypatch):
    """Off the loop (pure unit-test drive) it schedules nothing and returns cleanly.

    Mirrors test_ui_cmd_quick_omits_on_complete_without_running_loop: the get_running_loop
    try/except → None guard must swallow the off-loop RuntimeError.
    """
    import agent_cascade.ws_handlers as ws_handlers
    handler, _pool, instance, _broadcasts, started = _make_handler()
    instance.conversation = [  # 3 msgs → /rewind 1 removes exactly 1 → continue path reached
        {'role': 'system', 'content': 'sys'},
        {'role': 'user', 'content': 'u1'},
        {'role': 'assistant', 'content': 'a2'},
    ]

    scheduled = []
    monkeypatch.setattr(ws_handlers.asyncio, 'run_coroutine_threadsafe',
                        lambda coro, loop: scheduled.append(coro))

    reply = handler._ui_cmd_rewind('1')  # no running loop here

    assert scheduled == [], 'scheduled a push with no running loop to drive it'
    assert isinstance(reply, str) and 'Rewound 1 message' in reply
    assert len(started) == 1, 'the continue path must still run off-loop'


def test_rewind_default_n_is_one():
    """Bare /rewind parses to pop_count 1."""
    handler, pool, *_ = _make_handler()
    handler._ui_cmd_rewind('')
    assert pool.rollbacks and pool.rollbacks[0] == (INSTANCE, 1)


def test_rewind_parses_explicit_n():
    """/rewind 5 passes pop_count 5 through to surgical_rollback."""
    handler, pool, *_ = _make_handler()
    handler._ui_cmd_rewind('5')
    assert pool.rollbacks and pool.rollbacks[0] == (INSTANCE, 5)


def test_rewind_nonint_arg_falls_back_to_one():
    """/rewind abc falls back to pop_count 1 without raising (in-band same fallback)."""
    handler, pool, *_ = _make_handler()
    reply = handler._ui_cmd_rewind('abc')
    assert pool.rollbacks and pool.rollbacks[0] == (INSTANCE, 1)
    assert isinstance(reply, str)


def test_rewind_clamps_to_max():
    """N above rollback_max_count clamps to the configured maximum.

    Uses SimpleNamespace, NOT MagicMock: int(MagicMock()) coerces to 1 silently, which
    would clamp EVERY count to 1 and MASK the clamp (magicmock-default-coercion hazard).
    """
    handler, pool, *_ = _make_handler()
    pool.settings = SimpleNamespace(rollback_max_count=50)  # REAL int, not a mock
    handler._ui_cmd_rewind('999')
    assert pool.rollbacks and pool.rollbacks[0] == (INSTANCE, 50), \
        'N=999 must clamp to rollback_max_count=50'


def test_rewind_noop_reports_reason_no_continue():
    """When nothing can be removed (at the SYSTEM+first-USER floor), report and do NOT continue.

    Deleting the `removed == 0` early return would start a generation → started != [].
    """
    handler, pool, _instance, _broadcasts, started = _make_handler()
    # default conversation is a single SYSTEM message → nothing above the floor to remove.
    reply = handler._ui_cmd_rewind('1')
    assert 'Nothing to rewind' in reply, f'no-op path must report the reason: {reply!r}'
    assert started == [], 'must NOT continue after a no-op rollback'
