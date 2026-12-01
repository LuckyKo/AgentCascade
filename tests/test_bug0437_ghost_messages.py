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
        self.instance_state = {INSTANCE: {'messages': []}}
        # endpoints=None → no router → /models reports "No models configured".
        # endpoints=list   → router whose to_dict() returns those endpoint dicts.
        self.api_router = None if endpoints is None else _FakeRouter(endpoints)

    def get_instance(self, name):
        return self._inst

    def enqueue_message(self, name, content):
        # A ghost command MUST NEVER reach here — the early return is the whole point.
        self.enqueued.append((name, content))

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
