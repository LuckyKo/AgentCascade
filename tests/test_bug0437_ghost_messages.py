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
