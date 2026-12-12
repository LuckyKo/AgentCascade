"""Regression tests for the state-builder approval-field contract.

Background (see reports/approval_banner_disappears_INVESTIGATION.md):

    The user-approval banner intermittently appeared then disappeared on its own
    until a page refresh. Root cause: BOTH ``build_state_from_pool`` and
    ``build_stream_update_from_pool`` emitted an ``approvals`` field in every
    payload. A stream tick / full-state snapshot that was *built* before a pending
    approval was registered carried ``approvals: []``; when it was *delivered*
    after the dedicated ``{'type': 'approvals', ...}`` broadcast (which correctly
    included the new approval), the client's unconditional overwrite clobbered
    ``state.approvals`` back to ``[]`` and hid the banner.

The chosen fix (Option A) removes the ``approvals`` field from STREAM-UPDATE
payloads only, leaving it in full-state payloads (initial load / refresh still need
it). The dedicated ``approvals`` WS message (broadcast by ``_approval_loop``) is the
sole source of approval show/clear during active generation.

This module pins that invariant server-side:

    * ``build_stream_update_from_pool()`` output MUST NOT contain an ``approvals`` key.
    * ``build_state_from_pool()`` output MUST contain an ``approvals`` key.

Self-contained: no network, no live API, no real AgentPool construction — the pool is
a MagicMock, mirroring the conventions in test_refactor_name_resolution.py.
"""

import threading
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------------------
# Shared fake-pool builder
# ---------------------------------------------------------------------------

def _make_fake_pool(pending_approvals):
    """Build a MagicMock AgentPool sufficient to drive both state builders.

    ``pending_approvals`` is returned by ``operation_manager.list_pending_approvals()``
    so that ``_get_approvals(pool)`` surfaces a controlled value (we pass a non-empty
    list to make the full-state assertion meaningful).
    """
    instance = MagicMock()
    instance.conversation = []                # empty -> no cached version match
    instance._streaming_responses = None
    instance._compression_lock = threading.Lock()
    instance.compression_summary = ''

    pool = MagicMock()
    pool.get_instance.return_value = instance
    pool.instances = {}                        # dict(pool.instances) must work
    pool.slice_history_for_llm.side_effect = lambda msgs: list(msgs)
    pool.has_messages.return_value = False
    pool.get_queue_messages.return_value = []
    pool.stopped = False
    pool.is_paused.return_value = False

    om = MagicMock()
    om.list_pending_approvals.return_value = pending_approvals
    om.extra_work_folders_ro = []
    om.extra_work_folders_rw = []
    om.base_dir = '/tmp/fake-workspace'
    pool.operation_manager = om

    return pool


def _build_stream_update(pool):
    """Drive build_stream_update_from_pool far enough to reach its return dict.

    A fresh (uncached) instance forces the "recompute" branch, which lazily imports and
    calls ``_calc_stream_token_stats`` from streaming.py; we stand in for it with a
    sentinel so no real token math runs. Cache state is saved/restored around the call.
    """
    from agent_cascade.api_integration_pkg import state_builder, streaming

    saved_stats = dict(state_builder._cache_mgr.stream_token_stats)
    saved_versions = dict(state_builder._cache_mgr.stream_versions)
    try:
        with state_builder._cache_mgr._lock:
            state_builder._cache_mgr.stream_token_stats.clear()
            state_builder._cache_mgr.stream_versions.clear()

        # `*args` absorbs the trailing `version` argument added by the token-stats
        # cache-hit fix (build_stream_update_from_pool now passes current_version).
        def sentinel(pool_, name, conv, sr, resp, *args):
            return ({'tokens': 0, 'words': 0}, {'tokens': 0, 'words': 0})

        with patch.object(streaming, '_calc_stream_token_stats', sentinel):
            result = state_builder.build_stream_update_from_pool(pool, 'Maine')
    finally:
        with state_builder._cache_mgr._lock:
            state_builder._cache_mgr.stream_token_stats.clear()
            state_builder._cache_mgr.stream_versions.clear()
            state_builder._cache_mgr.stream_token_stats.update(saved_stats)
            state_builder._cache_mgr.stream_versions.update(saved_versions)

    return result


def _build_full_state(pool):
    """Drive build_state_from_pool to its return dict (no streaming cache involved)."""
    from agent_cascade.api_integration_pkg import state_builder

    return state_builder.build_state_from_pool(pool, 'Maine', generating=True)


# ---------------------------------------------------------------------------
# Invariant: stream updates must NOT carry approvals; full state MUST.
# ---------------------------------------------------------------------------

def test_stream_update_omits_approvals_key():
    """build_stream_update_from_pool() output must NOT contain an 'approvals' key.

    Regression: a stale stream tick (built before an approval was registered) used to
    carry ``approvals: []`` and, delivered after the dedicated approvals broadcast,
    clobbered live approval state on the client — hiding the banner.
    """
    pool = _make_fake_pool(pending_approvals=[{'request_id': 'r1', 'tool': 'shell_cmd'}])
    result = _build_stream_update(pool)

    assert isinstance(result, dict), 'expected a stream-update dict, got %r' % type(result)
    assert 'approvals' not in result, (
        "stream update must NOT include an 'approvals' key — approvals are delivered "
        "exclusively via the dedicated {'type':'approvals'} WS message from _approval_loop; "
        'including them here allows stale ticks to clobber live approval state.'
    )


def test_full_state_includes_approvals_key():
    """build_state_from_pool() output MUST contain an 'approvals' key.

    Initial load / page refresh still needs the current pending-approval snapshot, so
    full-state payloads keep the field even though stream updates no longer carry it.
    """
    sentinel = [{'request_id': 'r1', 'tool': 'shell_cmd'}]
    pool = _make_fake_pool(pending_approvals=sentinel)
    result = _build_full_state(pool)

    assert isinstance(result, dict), 'expected a full-state dict, got %r' % type(result)
    assert 'approvals' in result, (
        "full state MUST include an 'approvals' key — initial load / refresh relies on it."
    )
    # The value must be the live snapshot surfaced by _get_approvals(pool).
    assert result['approvals'] == sentinel


def test_stream_and_full_state_diverge_on_approvals():
    """The two builders diverge exactly on the 'approvals' key (the Option A contract).

    This is the sharpest statement of the invariant: same pool, one payload has the key
    and the other does not. It guards against someone "fixing" the stream update to
    re-add approvals, or accidentally dropping them from full state.
    """
    sentinel = [{'request_id': 'r1', 'tool': 'shell_cmd'}]
    pool = _make_fake_pool(pending_approvals=sentinel)

    stream_update = _build_stream_update(pool)
    full_state = _build_full_state(pool)

    assert isinstance(stream_update, dict) and isinstance(full_state, dict)
    assert 'approvals' not in stream_update
    assert 'approvals' in full_state


# ---------------------------------------------------------------------------
# BUG_0005: UI serialization cache must cover Pydantic Message objects, not just dicts.
# ---------------------------------------------------------------------------

def test_serialize_message_caches_pydantic_message_object():
    """Serializing a stable Pydantic Message twice must hit the UI cache on tick 2.

    Regression (BUG_0005): the UI serialization cache was gated on
    ``isinstance(msg, dict)`` at the store site, so committed-conversation
    ``Message`` objects were NEVER cached. Every streaming tick therefore re-ran
    ``model_dump()`` + normalization for every unchanged history message — the
    dominant per-tick latency cost.

    This test serializes the SAME Message object (stable identity, never mutated
    in-place) at index>0 twice and asserts the second call is served from the cache.
    """
    from agent_cascade.api_integration_pkg import state_builder
    from agent_cascade.llm.schema import Message

    msg = Message(role='user', content='stable committed history turn')

    # Tick 1: cold serialize (index>0 => eligible for caching).
    first = state_builder.serialize_message(msg, index=5, for_ui=True)
    assert isinstance(first, dict)
    assert first['role'] == 'user'
    assert first['content'] == 'stable committed history turn'
    # The store branch must have populated the instance-attached cache.
    assert getattr(msg, '_ui_cache', None) is not None, (
        'BUG_0005 regression: serialize_message() did not store a Pydantic '
        'Message object in the UI cache on tick 1 — caching is broken.'
    )

    # Tick 2: same stable object. Mutate the instance-attached cache so we can
    # prove the returned dict came from the cache, not a re-dump.
    msg._ui_cache['content'] = '__CACHED_SENTINEL__'

    second = state_builder.serialize_message(msg, index=5, for_ui=True)
    assert second['content'] == '__CACHED_SENTINEL__', (
        'BUG_0005 regression: tick 2 did not hit the UI cache — it re-serialized '
        'the Message object instead of serving the cached dict.'
    )


def test_serialize_message_does_not_cache_latest_turn():
    """The index>0 guard must be preserved: the latest turn (index=0) is never cached.

    Complements BUG_0005 — extending the cache to Message objects must NOT let the
    latest-turn message (index=0, still mutating during streaming) leak into the cache.
    """
    from agent_cascade.api_integration_pkg import state_builder
    from agent_cascade.llm.schema import Message

    msg = Message(role='assistant', content='latest in-flight turn')

    result = state_builder.serialize_message(msg, index=0, for_ui=True)
    assert result['content'] == 'latest in-flight turn'
    # Directly verify that _ui_cache was NOT set for index=0 messages
    assert getattr(msg, '_ui_cache', None) is None, (
        'BUG_0005 guard violated: index=0 (latest turn) message was cached — it '
        'is still mutating during streaming and must always be serialized fresh.'
    )


def test_serialize_message_address_recycling_isolation():
    """Verify that when a Message object is GC'd, a new Message at the same address NEVER returns stale cached data.

    Regression guard for Phase 4 id() collision bug where user messages were replaced by random agent messages.
    """
    import gc
    from agent_cascade.api_integration_pkg import state_builder
    from agent_cascade.llm.schema import Message

    msg1 = Message(role='assistant', content='Old agent message from previous turn')
    _ = state_builder.serialize_message(msg1, index=1, for_ui=True)
    assert getattr(msg1, '_ui_cache', None) is not None
    assert getattr(msg1, '_ui_cache')['content'] == 'Old agent message from previous turn'

    # Force GC to recycle the memory block so msg2 likely lands at the same address
    del msg1
    gc.collect()
    msg2 = Message(role='user', content='New user message in fresh turn')

    serialized_msg2 = state_builder.serialize_message(msg2, index=1, for_ui=True)
    assert serialized_msg2['role'] == 'user'
    assert serialized_msg2['content'] == 'New user message in fresh turn'
    assert serialized_msg2['content'] != 'Old agent message from previous turn'

    # Verify isolation mechanism: msg2's cache is independent (not inherited from msg1's address)
    assert getattr(msg2, '_ui_cache', None) is not None  # msg2 got its own fresh cache
    assert msg2._ui_cache['content'] == 'New user message in fresh turn'


# ---------------------------------------------------------------------------
# BUG_0004: total_tokens must NOT double-count the streaming partial.
# ---------------------------------------------------------------------------

def test_stream_token_stats_no_double_count_of_partial():
    """BUG_0004 regression: h_stats and r_stats must be computed over DISJOINT sets.

    Background: ``total_tokens = h_stats['tokens'] + r_stats['tokens']``. Before the fix,
    ``h_stats`` was computed over ``conv_snapshot + stream_resp_snapshot`` (committed
    history PLUS the in-flight streaming partial) while ``r_stats`` was computed over the
    same partial — so the partial's tokens were counted twice. The displayed counter was
    inflated by exactly the streaming-partial token count during active reasoning streaming.

    The fix computes h_stats over the committed conversation ONLY and r_stats over the
    in-flight partial ONLY. Because ``get_history_stats`` is additive per message, for a
    conversation with committed messages C and a streaming partial P:

        total_tokens == get_history_stats(C)['tokens'] + get_history_stats(P)['tokens']

    i.e. the sum equals stats over (C + P) with NO overlap. Under the old code this test
    fails by exactly ``get_history_stats(P)['tokens']`` — making it a real regression guard.
    """
    from agent_cascade.api_integration_pkg import streaming
    from agent_cascade.utils.utils import get_history_stats

    # Committed history C (stable within the turn) and in-flight streaming partial P.
    c1 = {'role': 'user', 'content': 'committed question one with several words'}
    c2 = {'role': 'assistant', 'content': 'committed answer two with a different length of text here'}
    p1 = {'role': 'assistant', 'content': 'in-flight partial reasoning that is still being streamed out token by token'}

    committed = [c1, c2]
    partial = [p1]

    # A pool whose slice_history_for_llm is the identity (no truncation), so active_h == C.
    pool = MagicMock()
    pool.slice_history_for_llm.side_effect = lambda msgs: list(msgs)

    h_stats, r_stats = streaming._calc_stream_token_stats_uncached(
        pool, committed, partial, responses=None,
    )

    # h_stats must equal stats over the COMMITTED history only (no partial).
    assert h_stats['tokens'] == get_history_stats(committed)['tokens'], (
        'BUG_0004 regression: h_stats must be computed over the committed conversation ONLY '
        '(no streaming partial); got %d, expected %d'
        % (h_stats['tokens'], get_history_stats(committed)['tokens'])
    )

    # r_stats must equal stats over the IN-FLIGHT PARTIAL only.
    assert r_stats['tokens'] == get_history_stats(partial)['tokens'], (
        'BUG_0004 regression: r_stats must be computed over the streaming partial ONLY; '
        'got %d, expected %d'
        % (r_stats['tokens'], get_history_stats(partial)['tokens'])
    )

    # The invariant required by the task: total_tokens == stats(C) + stats(P), no overlap.
    total = h_stats['tokens'] + r_stats['tokens']
    expected_total = get_history_stats(committed)['tokens'] + get_history_stats(partial)['tokens']
    assert total == expected_total, (
        'BUG_0004 regression: total_tokens (%d) must equal stats(C)+stats(P) (%d) with no '
        'double-counting of the streaming partial' % (total, expected_total)
    )

    # Sanity: the partial is non-trivial so a double-count would actually be visible.
    assert get_history_stats(partial)['tokens'] > 0


def test_stream_token_stats_empty_partial_is_zero():
    """With no in-flight streaming partial, r_stats must be {0, 0} and total == stats(C)."""
    from agent_cascade.api_integration_pkg import streaming
    from agent_cascade.utils.utils import get_history_stats

    committed = [{'role': 'user', 'content': 'only committed history here'}]
    pool = MagicMock()
    pool.slice_history_for_llm.side_effect = lambda msgs: list(msgs)

    h_stats, r_stats = streaming._calc_stream_token_stats_uncached(
        pool, committed, None, responses=None,
    )

    assert r_stats == {'tokens': 0, 'words': 0}, (
        'r_stats must be zero when there is no streaming partial; got %r' % r_stats
    )
    assert h_stats['tokens'] + r_stats['tokens'] == get_history_stats(committed)['tokens']


# ── Manual KV Save/Load buttons: kv_state_capable field (todo #109, BUILD) ───
# The field reflects the PER-ENDPOINT state_save_enabled capability ONLY, never the
# global state_kv_save_enabled automatic-checkpoint toggle (off in the live config).
# Both serialization sites (_serialize_instance, get_agent_state_from_pool) route
# through the single _kv_capable helper to prevent the two-blocks drift trap.

_CAPABLE_EP = {'state_save_enabled': True, 'api_base': 'http://127.0.0.1:1234/v1', 'model': 'm'}
_NONCAP_EP = {'state_save_enabled': False, 'api_base': 'http://127.0.0.1:1234/v1', 'model': 'm'}


def _mk_inst(endpoint):
    inst = MagicMock()
    inst.instance_name = 'agent-1'
    inst.agent_class = 'assistant'
    inst._state_lock = threading.RLock()
    inst._compression_lock = threading.RLock()
    inst.conversation = []
    inst._last_endpoint_config = endpoint
    return inst


def _mk_pool(inst):
    pool = MagicMock()
    pool.get_instance = lambda name: inst if name == inst.instance_name else None
    pool.is_instance_halted = lambda name: False
    pool.has_messages = lambda name: False
    pool.get_queue_messages = lambda name: []
    pool.is_paused = lambda: False
    return pool


class TestKvStateCapableField:

    def test_kv_capable_predicate_true(self):
        from agent_cascade.api_integration_pkg import state_builder
        inst = _mk_inst(_CAPABLE_EP)
        assert state_builder._kv_capable(inst) is True

    def test_kv_capable_predicate_false_and_none(self):
        from agent_cascade.api_integration_pkg import state_builder
        assert state_builder._kv_capable(_mk_inst(_NONCAP_EP)) is False
        assert state_builder._kv_capable(_mk_inst(None)) is False

    def test_get_agent_state_includes_capable_true(self):
        from agent_cascade.api_integration_pkg import state_builder
        inst = _mk_inst(_CAPABLE_EP)
        out = state_builder.get_agent_state_from_pool(_mk_pool(inst), 'agent-1')
        assert 'kv_state_capable' in out
        assert out['kv_state_capable'] is True

    def test_get_agent_state_includes_capable_false(self):
        from agent_cascade.api_integration_pkg import state_builder
        inst = _mk_inst(_NONCAP_EP)
        out = state_builder.get_agent_state_from_pool(_mk_pool(inst), 'agent-1')
        assert 'kv_state_capable' in out
        assert out['kv_state_capable'] is False

    def test_serialize_instance_includes_capable(self):
        """Close the drift trap directly: _serialize_instance output carries the field."""
        from agent_cascade.api_integration_pkg import state_builder
        for endpoint, expected in ((_CAPABLE_EP, True), (_NONCAP_EP, False)):
            inst = _mk_inst(endpoint)
            pool = _mk_pool(inst)
            out = state_builder._serialize_instance(inst, pool)
            assert 'kv_state_capable' in out
            assert out['kv_state_capable'] is expected


class TestSerializeInstanceActive:
    """``_serialize_instance.active`` must drop for a HELD (halted or globally-paused) RUNNING
    agent so the frontend's per-agent panel indicator stops faking "generating". ``is_halted``
    stays strictly per-instance; global pause is a separate signal."""

    def test_active_false_when_halted_or_paused(self):
        from agent_cascade.agent_instance import AgentState
        from agent_cascade.api_integration_pkg import state_builder

        # Baseline: RUNNING, not halted, not paused → active True, is_halted False.
        inst = _mk_inst(None)
        inst.state = AgentState.RUNNING
        out = state_builder._serialize_instance(inst, _mk_pool(inst))
        assert out['active'] is True and out['is_halted'] is False

        # Per-instance halt: active drops, is_halted True.
        inst2 = _mk_inst(None)
        inst2.state = AgentState.RUNNING
        pool2 = _mk_pool(inst2)
        pool2.is_instance_halted = lambda name: True
        out2 = state_builder._serialize_instance(inst2, pool2)
        assert out2['active'] is False and out2['is_halted'] is True

        # Global pause (not halted): active drops, but is_halted stays False.
        inst3 = _mk_inst(None)
        inst3.state = AgentState.RUNNING
        pool3 = _mk_pool(inst3)
        pool3.is_paused = lambda: True
        out3 = state_builder._serialize_instance(inst3, pool3)
        assert out3['active'] is False and out3['is_halted'] is False


def test_serialize_message_bare_number_content_stringifies():
    """BUG_0204: bare-number reply must render, not blank — 0 (falsy) AND 42 (truthy)."""
    import agent_cascade.api_integration_pkg.state_builder as state_builder
    for content_in, expected in {42:'42', 0:'0', 3.14:'3.14', -7:'-7',
                                  '42':'42', '':'', None:''}.items():
        out = state_builder.serialize_message(
            {'role':'assistant','content':content_in}, index=None, use_cache=False, for_ui=True)
        assert out['content'] == expected, f"{content_in!r} -> {out['content']!r}"
        assert isinstance(out['content'], str)


def test_serialize_message_multimodal_captions_surface():
    """BUG_0559: audio/video captions must reach the UI like image captions.

    serialize_message normalizes multimodal content lists; the image branch always
    appended ``Caption:`` when present, but audio/video dropped it. All three
    modalities must surface their caption.
    """
    import agent_cascade.api_integration_pkg.state_builder as state_builder
    msg = {'role': 'user', 'content': [
        {'image': 'x.png', 'caption': 'a cat'},
        {'audio': 'a.mp3', 'caption': 'male vocalist'},
        {'video': 'v.mp4', 'caption': 'a dog running'},
    ]}
    out = state_builder.serialize_message(msg, index=None, use_cache=False, for_ui=True)
    c = out['content']
    assert 'a cat' in c and '![image](x.png)' in c
    assert 'male vocalist' in c and '![audio](a.mp3)' in c
    assert 'a dog running' in c and '![video](v.mp4)' in c


def test_serialize_message_multimodal_no_caption_falls_back():
    """BUG_0559: media without a caption renders the bare link (no ``Caption:``)."""
    import agent_cascade.api_integration_pkg.state_builder as state_builder
    msg = {'role': 'user', 'content': [
        {'audio': 'a.mp3'},
        {'video': 'v.mp4'},
    ]}
    out = state_builder.serialize_message(msg, index=None, use_cache=False, for_ui=True)
    c = out['content']
    assert '![audio](a.mp3)' in c
    assert '![video](v.mp4)' in c
    assert 'Caption:' not in c


def test_serialize_message_multimodal_object_form_captions():
    """BUG_0559: object-form (non-dict) media items surface captions via getattr.

    Pins the ``getattr(item, 'caption', None)`` branch (state_builder ~1008-1019)
    that the dict-form tests do not exercise.
    """
    import types
    import agent_cascade.api_integration_pkg.state_builder as state_builder
    content = [
        types.SimpleNamespace(audio='a.mp3', caption='a song', image=None, video=None),
        types.SimpleNamespace(video='v.mp4', caption='a clip', image=None, audio=None),
    ]
    out = state_builder.serialize_message(
        {'role': 'user', 'content': content}, index=None, use_cache=False, for_ui=True)
    c = out['content']
    assert 'a song' in c and '![audio](a.mp3)' in c
    assert 'a clip' in c and '![video](v.mp4)' in c


# ---------------------------------------------------------------------------
# Invariant: stream_update reports a SESSION-LEVEL "anything generating?" flag.
# ---------------------------------------------------------------------------
# The frame is built for a NAMED instance, but the flag drives the GLOBAL client
# state.generating latch, so it must be "is ANY instance in the pool active" (state in
# ACTIVE_STATES = RUNNING/SLEEPING/COMPLETING), NEVER the named instance's own bit. A
# tab-click request_state or a new-sub-agent boot builds a frame for an IDLE instance
# while the root still streams — a per-instance read would unlatch the global UI mid-turn
# (spurious New Session / Refresh Soul enable). Pins both the original stopped-tab lock
# (all idle -> False) and the per-instance over-correction (idle frame while a peer is
# active -> True).

from agent_cascade.agent_instance import AgentState


def _set_pool_instances(pool, named_state, *extra_states):
    """Populate pool.instances with lock-guarded AgentState instances.

    ``named_state`` is the state of the 'Maine' instance (what _build_stream_update builds
    a frame FOR). ``extra_states`` are additional pool instances (e.g. a RUNNING root).
    Mirrors how _pool_has_active_instance reads inst._state_lock then inst.state.
    """
    named = pool.get_instance.return_value          # already has conversation=[] etc.
    named.state = named_state
    named._state_lock = threading.RLock()
    # Keep is_running consistent with the state so these pins also fail the OLD per-instance
    # `bool(instance.is_running)` implementation (SLEEPING and idle-frame-while-peer-active),
    # not just vacuously pass the new session-level one.
    named.is_running = (named_state == AgentState.RUNNING)
    pool.instances = {'Maine': named}
    for idx, state in enumerate(extra_states):
        peer = MagicMock()
        peer.state = state
        peer._state_lock = threading.RLock()
        peer.conversation = []
        peer._streaming_responses = None
        peer._compression_lock = threading.Lock()
        peer.compression_summary = ''
        pool.instances[f'peer_{idx}'] = peer
    return named


def test_stream_update_generating_false_when_nothing_active():
    """All instances IDLE (fresh restart / stopped session) -> generating=False."""
    pool = _make_fake_pool([])
    _set_pool_instances(pool, AgentState.IDLE)      # only the named instance, IDLE
    result = _build_stream_update(pool)
    assert result is not None
    assert result['generating'] is False, (
        'with nothing active in the pool the frame must report generating=False so the '
        'client lowers the latch and re-enables New Session / Refresh Soul (the original '
        'stopped-tab lock was a hardcoded True)'
    )


def test_stream_update_generating_true_for_named_running_instance():
    """Named instance RUNNING -> generating=True (streaming stays latched)."""
    pool = _make_fake_pool([])
    _set_pool_instances(pool, AgentState.RUNNING)
    result = _build_stream_update(pool)
    assert result is not None
    assert result['generating'] is True, (
        'a running instance must keep generating=True so the client latch stays latched '
        'and streaming is not prematurely unlocked'
    )


def test_stream_update_generating_true_while_agent_sleeps():
    """An agent waiting on async tools (SLEEPING) is still mid-turn -> generating=True."""
    pool = _make_fake_pool([])
    _set_pool_instances(pool, AgentState.SLEEPING)
    result = _build_stream_update(pool)
    assert result is not None
    assert result['generating'] is True, (
        'SLEEPING is an active (mid-turn) state; generating must stay True so a snapshot '
        'of a sleeping agent never fakes-idle a live run'
    )


def test_stream_update_generating_true_for_idle_frame_while_root_running():
    """Major-2 regression: frame built for an IDLE new sub-agent while a root RUNS.

    request_state / boot build a stream_update FOR the idle sub-agent (named instance IDLE)
    while the root is still RUNNING elsewhere in the pool. Because the flag is global it
    must stay True — a per-instance read of the named (IDLE) instance would unlatch the
    client mid-turn on every sub-agent spawn.
    """
    pool = _make_fake_pool([])
    _set_pool_instances(pool, AgentState.IDLE, AgentState.RUNNING)  # Maine idle, root running
    # The frame we build FOR is itself idle, so True can only come from the session scan.
    assert pool.get_instance.return_value.state is AgentState.IDLE
    result = _build_stream_update(pool)
    assert result is not None
    assert result['generating'] is True, (
        'a frame built for an IDLE sub-agent while the root is RUNNING must report '
        'generating=True (session-level), else the client unlatches mid-turn on spawn'
    )


def test_pool_settings_snapshot_includes_effort_caps():
    """build_pool_settings_snapshot surfaces effort_turn_caps / effort_nested_caps so the
    sidebar can render a per-notch description. Values come from settings.py (the single
    source of truth) and stay JSON-serializable (WS broadcast / settings endpoint)."""
    import json
    from agent_cascade import settings
    from agent_cascade.agent_instance import PoolSettings
    from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot

    class _StubPool:
        """Minimal pool surface build_pool_settings_snapshot needs (no om / disabled_tools)."""
        settings = PoolSettings()
        llm_cfg = {}

    snap = build_pool_settings_snapshot(_StubPool())

    assert 'effort_turn_caps' in snap, 'effort_turn_caps missing from pool_settings snapshot'
    assert 'effort_nested_caps' in snap, 'effort_nested_caps missing from pool_settings snapshot'
    # Mirrors the settings.py constants exactly (low/med/high capped, ultra None).
    assert snap['effort_turn_caps'] == dict(settings.EFFORT_TURN_CAPS)
    assert snap['effort_nested_caps'] == dict(settings.EFFORT_NESTED_CAPS)
    # Pin the concrete defaults so a silent cap change is caught.
    assert snap['effort_turn_caps'] == {'low': 30, 'medium': 50, 'high': 100, 'ultra': None}
    assert snap['effort_nested_caps'] == {'low': 1, 'medium': 3, 'high': 7, 'ultra': None}
    # Survives the JSON round-trip the broadcast endpoint performs.
    for key in ('effort_turn_caps', 'effort_nested_caps'):
        assert json.loads(json.dumps(snap[key])) == snap[key], f'{key} not JSON-safe'
