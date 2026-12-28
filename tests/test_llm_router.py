"""BUG_0503 unit tests for the tiered-routing decision module (llm_router.decide).

Pure unit tests — no LLM, no pool, no network. All pool/instance/endpoint state is
duck-typed SimpleNamespace so the router's dependency-light contract is exercised
directly. Score fixtures are computed deterministically against the documented weights.
"""

import logging
from types import SimpleNamespace

import pytest

from agent_cascade import llm_router
from agent_cascade.agent_instance import PoolSettings
from agent_cascade.llm_router import (
    WEAK,
    STRONG,
    _resolve_targets,
    decide,
)
from tests.conftest import _add_endpoint


def _pool(**overrides):
    settings = {
        'tiered_routing_enabled': True,
        'weak_model': 'cheap-model',
        'strong_model': '',
        'weak_endpoint_id': None,
        'strong_endpoint_id': None,
        'tier_threshold': 0.55,
        'tier_class_weights': 'Compressor:0.2,Coder:0.65,Security:0.8',
        'effort_level': 'low',
    }
    settings.update(overrides)
    return SimpleNamespace(settings=SimpleNamespace(**settings), api_router=None)


def _instance(agent_class='Compressor', routed_tier=None, auto_effort_score=None, **extra):
    return SimpleNamespace(
        agent_class=agent_class,
        routed_tier=routed_tier,
        auto_effort_score=auto_effort_score,
        effort_level_override=None,
        **extra,
    )


def _user(text):
    return {'role': 'user', 'content': text}


def _router(get_endpoint_fn):
    """api_router double exposing only get_endpoint (what decide() uses)."""
    return SimpleNamespace(get_endpoint=get_endpoint_fn)


# ── feature-disabled → always strong, zero side effects ──────────────────────

def test_disabled_flag_is_strong_no_targets():
    pool = _pool(tiered_routing_enabled=False)
    d = decide(_instance(), [_user('hi')], pool)
    assert d.tier == STRONG
    assert d.reason == 'disabled'
    assert d.model_override is None
    assert d.endpoint_id is None


def test_no_weak_target_is_strong():
    pool = _pool(weak_model='', weak_endpoint_id=None)
    d = decide(_instance(), [_user('hi')], pool)
    assert d.tier == STRONG
    assert d.reason == 'disabled'


# ── score boundary (weak for easy, strong for hard) ──────────────────────────

def test_easy_turn_is_weak():
    # effort low(0.1)*0.45 + short(0.1)*0.20 + Compressor(0.2)*0.15 + history(0.2)*0.20 = 0.135
    pool = _pool()
    d = decide(_instance(agent_class='Compressor'), [_user('hi')], pool)
    assert d.tier == WEAK
    assert d.reason == 'score'
    assert d.score == pytest.approx(0.135)
    assert d.model_override == 'cheap-model'  # same-endpoint swap, no endpoint_id


def test_hard_turn_is_strong():
    # ultra effort(1.0)*0.45 + long turn(0.8)*0.20 + Security(0.8)*0.15 + history(0.2)*0.20 = 0.77
    pool = _pool(effort_level='ultra')
    msg = _user('x' * 30000)
    d = decide(_instance(agent_class='Security'), [msg], pool)
    assert d.tier == STRONG
    assert d.reason == 'score'
    assert d.score == pytest.approx(0.77)


@pytest.mark.parametrize('threshold,expected_tier', [
    (0.1, STRONG),   # 0.135 >= 0.1
    (0.2, WEAK),     # 0.135 < 0.2
    (0.55, WEAK),
    (0.134, STRONG),
])
def test_threshold_moves_split(threshold, expected_tier):
    pool = _pool(tier_threshold=threshold)
    d = decide(_instance(agent_class='Compressor'), [_user('hi')], pool)
    assert d.tier == expected_tier


# ── sticky short-circuit ──────────────────────────────────────────────────────

def test_sticky_overrides_score():
    pool = _pool()
    inst = _instance(routed_tier=STRONG)
    d = decide(inst, [_user('hi')], pool)
    assert d.tier == STRONG
    assert d.reason == 'sticky'
    assert d.score == 1.0


# ── vision gate ───────────────────────────────────────────────────────────────

def test_vision_content_forces_strong_when_weak_lacks_vision():
    ep = SimpleNamespace(vision_enabled=False, max_input_tokens=128000)
    pool = _pool(weak_endpoint_id='ep1', weak_model='')
    pool.api_router = _router(lambda eid: ep if eid == 'ep1' else None)
    msg = {'role': 'user', 'content': [{'image': 'http://x/y.png'}]}
    d = decide(_instance(), [msg], pool)
    assert d.tier == STRONG
    assert d.reason == 'vision'


# ── user retry signal ─────────────────────────────────────────────────────────

@pytest.mark.parametrize('text,expected', [
    ('try again', True),
    ('please Try It Again', True),
    ('redo the file', True),
    ("that's wrong", True),
    ('fix it', True),
    ('keep going', True),
    ('no, try a different approach', True),
    ('explain the architecture', False),
    ('hello there', False),
])
def test_retry_signal_table(text, expected):
    assert llm_router._is_retry_signal([_user(text)]) is expected


def test_user_retry_arms_sticky():
    pool = _pool()
    inst = _instance()
    d = decide(inst, [_user('try again')], pool)
    assert d.tier == STRONG
    assert d.reason == 'user_retry'
    assert inst.routed_tier == STRONG  # sticky armed


# ── endpoint-level weak routing: fit gate + config_missing degrade ────────────

def test_weak_endpoint_token_fit_degrades_to_strong():
    ep = SimpleNamespace(vision_enabled=True, max_input_tokens=100)
    pool = _pool(weak_endpoint_id='ep1', weak_model='')
    pool.api_router = _router(lambda eid: ep if eid == 'ep1' else None)
    d = decide(_instance(agent_class='Compressor'), [_user('y' * 1000)], pool)
    assert d.tier == STRONG
    assert d.reason == 'token_fit'


def test_weak_endpoint_missing_degrades_to_strong():
    pool = _pool(weak_endpoint_id='nope', weak_model='')
    pool.api_router = _router(lambda eid: None)
    d = decide(_instance(agent_class='Compressor'), [_user('hi')], pool)
    assert d.tier == STRONG
    assert d.reason == 'config_missing'


def test_weak_endpoint_ok_routes_endpoint_id():
    ep = SimpleNamespace(vision_enabled=True, max_input_tokens=128000)
    pool = _pool(weak_endpoint_id='ep1', weak_model='')
    pool.api_router = _router(lambda eid: ep if eid == 'ep1' else None)
    d = decide(_instance(agent_class='Compressor'), [_user('hi')], pool)
    assert d.tier == WEAK
    assert d.endpoint_id == 'ep1'
    assert d.model_override is None  # endpoint-level → *_model ignored


# ── auto_effort_score overrides notch ─────────────────────────────────────────

def test_auto_effort_score_overrides_notch():
    # auto_effort_score (0..1) overrides the notch-derived effort component. With an
    # otherwise-identical easy turn, score(1.0) - score(0.0) == the effort weight (0.45),
    # proving the score feeds through rather than being ignored. (Effort alone is only
    # 45% of the 0.55 threshold, so it must be compared as a delta, not asserted strong.)
    pool = _pool()
    s_hi = decide(_instance(auto_effort_score=1.0), [_user('hi')], pool).score
    s_lo = decide(_instance(auto_effort_score=0.0), [_user('hi')], pool).score
    assert s_hi - s_lo == pytest.approx(0.45)


# ── PoolSettings.from_dict round-trip of the 7 tiered-routing keys ────────────

def test_pool_settings_from_dict_roundtrips_tiered_keys():
    # from_dict filters kwargs by hasattr, so every tiered key must survive a round-trip.
    d = {
        'tiered_routing_enabled': True,
        'weak_model': 'gpt-mini',
        'strong_model': 'gpt-max',
        'weak_endpoint_id': 'uuid-weak',
        'strong_endpoint_id': 'uuid-strong',
        'tier_threshold': 0.42,
        'tier_class_weights': 'Coder:0.6',
    }
    ps = PoolSettings.from_dict(d)
    for key, val in d.items():
        assert getattr(ps, key) == val


# ── Fix 3: endpoint-wins contract at the resolve seam ─────────────────────────

def test_resolve_targets_endpoint_wins_over_model():
    # Endpoint-level tier carries its own model → model_override must be None even when
    # *_model is also set (matches the documented PoolSettings per-tier contract).
    settings = SimpleNamespace(weak_model='m', weak_endpoint_id='e',
                               strong_model='s', strong_endpoint_id='')
    assert _resolve_targets(None, settings, WEAK) == (None, 'e')
    # No endpoint → model-only swap; empty model → None override.
    settings2 = SimpleNamespace(weak_model='m', weak_endpoint_id='',
                                strong_model='', strong_endpoint_id='')
    assert _resolve_targets(None, settings2, WEAK) == ('m', None)
    assert _resolve_targets(None, settings2, STRONG) == (None, None)


# ── E7: call_with_fallback(preferred_endpoint_id=...) prepends cfg (real router) ─

def test_E7_preferred_endpoint_id_prepends_cfg(router):
    import agent_cascade.api_router_pkg.router as router_mod
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        _add_endpoint(router, 'pe', 'http://pe-api', model='pe-model', max_retries=0)
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])
        called = []
        def call_fn(cfg, *a, **k):
            called.append(cfg['api_base'])
            return 'ok'
        result = router.call_with_fallback('coder', call_fn, preferred_endpoint_id='ep_pe')
        assert result == 'ok'
        # Preferred endpoint's cfg is prepended → tried first, before the assigned chain.
        assert called[0] == 'http://pe-api'
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


def test_E7_unknown_preferred_endpoint_chain_unchanged(router):
    # Control: an unknown id must NOT alter the resolved chain (fail-safe).
    import agent_cascade.api_router_pkg.router as router_mod
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a'])
        called = []
        def call_fn(cfg, *a, **k):
            called.append(cfg['api_base'])
            return 'ok'
        router.call_with_fallback('coder', call_fn, preferred_endpoint_id='no-such-uuid')
        # Chain unchanged → the assigned primary is tried first (preferred not injected).
        assert called[0] == 'http://a-api'
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


# ── BUG_0743: cursor > 0 (failover advance) suppresses the preferred prepend ─

def test_E7_cursor_advance_suppresses_preferred_prepend(router):
    """After advance_instance_endpoint, the rotated chain heads the retry instead
    of the pinned preferred endpoint; cursor 0 still prepends."""
    import agent_cascade.api_router_pkg.router as router_mod
    orig = router_mod.SANITY_PROBE_ENABLED
    router_mod.SANITY_PROBE_ENABLED = False
    try:
        _add_endpoint(router, 'pe', 'http://pe-api', model='pe-model', max_retries=0)
        _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
        _add_endpoint(router, 'b', 'http://b-api', model='model-b', max_retries=0)
        router.set_agent_priorities('coder', ['ep_a', 'ep_b'])
        called = []

        def call_fn(cfg, *a, **k):
            called.append(cfg['api_base'])
            return 'ok'

        router.call_with_fallback('coder', call_fn, preferred_endpoint_id='ep_pe',
                                  agent_instance_name='inst-0743')
        assert called[0] == 'http://pe-api'  # cursor 0: prepend active

        called.clear()
        assert router.advance_instance_endpoint('inst-0743') == 1
        router.call_with_fallback('coder', call_fn, preferred_endpoint_id='ep_pe',
                                  agent_instance_name='inst-0743')
        # Rotated chain (cursor 1 → head is ep_b) heads the retry, not the preferred.
        assert called[0] == 'http://b-api'
        assert called[0] != 'http://pe-api'
    finally:
        router_mod.SANITY_PROBE_ENABLED = orig


def test_E7_inner_loop_head_names_preferred_at_cursor0_then_rotated(router):
    """BUG_0743 residual observability: _inner_loop_endpoint_head must name the
    preferred endpoint actually used at cursor 0, then the rotated head after
    advance_instance_endpoint (prepend suppressed); no preferred id → unchanged."""
    from agent_cascade.engine.helpers import _inner_loop_endpoint_head, _preferred_endpoint_id_for

    _add_endpoint(router, 'pe', 'http://pe-api', model='pe-model', max_retries=0)
    _add_endpoint(router, 'a', 'http://a-api', model='model-a', max_retries=0)
    _add_endpoint(router, 'b', 'http://b-api', model='model-b', max_retries=0)
    router.set_agent_priorities('coder', ['ep_a', 'ep_b'])

    # Resolver reads the decide memo verbatim (exact tier.endpoint_id, incl. score-strong
    # and endpoint_id=None branches); unset memo → None, never re-derived.
    assert _preferred_endpoint_id_for(_instance(_preferred_endpoint_id='ep_pe')) == 'ep_pe'
    assert _preferred_endpoint_id_for(_instance()) is None
    assert _preferred_endpoint_id_for(_instance(_preferred_endpoint_id=None)) is None

    # Default-off byte-identity: no preferred id → rotated chain head at cursor 0.
    assert _inner_loop_endpoint_head(router, 'coder', 'inst-0743-res') == 'model-a@http://a-api'
    # Unknown preferred id → router.py falls back to the resolved chain unchanged.
    assert _inner_loop_endpoint_head(router, 'coder', 'inst-0743-res',
                                     preferred_endpoint_id='ep_nope') == 'model-a@http://a-api'
    # Pinned preferred endpoint at cursor 0 → preferred model@api_base, not rotated head.
    assert _inner_loop_endpoint_head(router, 'coder', 'inst-0743-res',
                                     preferred_endpoint_id='ep_pe') == 'pe-model@http://pe-api'
    assert router.advance_instance_endpoint('inst-0743-res') == 1
    # Cursor > 0 → prepend suppressed → rotated head (ep_b) for both forms.
    assert _inner_loop_endpoint_head(router, 'coder', 'inst-0743-res',
                                     preferred_endpoint_id='ep_pe') == 'model-b@http://b-api'
    assert _inner_loop_endpoint_head(router, 'coder', 'inst-0743-res') == 'model-b@http://b-api'
    # Never raise: unresolvable chain → None.
    def _boom(*a, **k):
        raise RuntimeError('chain boom')

    assert _inner_loop_endpoint_head(
        SimpleNamespace(get_endpoint_chain=_boom), 'coder', 'inst-0743-res') is None

# ── E8: tool-arg rejection catch site arms sticky (real dispatch), gated on flag ─

def _dispatch_and_read_sticky(tiered_enabled: bool):
    """Drive the real ToolExecMixin._dispatch_single_tool with a dispatcher whose
    execute_tool raises ToolArgumentValidationError(reason='invalid_json'), and return
    the post-call instance.routed_tier. This exercises the catch-site escalation
    (and its tiered_routing_enabled gate) end-to-end without a real tool or LLM."""
    from agent_cascade.exceptions import ToolArgumentValidationError
    from agent_cascade.engine.tool_execution import ToolExecMixin

    pool = SimpleNamespace(settings=SimpleNamespace(
        tiered_routing_enabled=tiered_enabled, cache_threshold_chars=1_000_000))

    def _raise(exc):
        def _ex(*a, **k):
            raise exc
        return _ex

    exc = ToolArgumentValidationError(
        'invalid tool arguments', tool_name='some_tool', reason='invalid_json')

    class _Probe(ToolExecMixin):
        def __init__(self):
            self.pool = pool
            self.compression_handler = None
            self.tool_dispatcher = SimpleNamespace(execute_tool=_raise(exc))
        def _resolve_dispatch_batch_flags(self, *a, **k):
            return (False,) * 6
        def _cache_tool_output(self, *a, **k):
            pass

    inst = SimpleNamespace(routed_tier=None)
    # terminate_active=True skips the post-dispatch _consume_terminate_tools latch (no
    # such collaborator here); tel=None skips telemetry; compression_handler falsy skips
    # post-processing — none are relevant to the escalation seam under test.
    _Probe()._dispatch_single_tool(
        inst, 'probe_inst', 'some_tool', {}, [], None,
        set(), set(), set(), 0, None, True,
    )
    return inst.routed_tier


def test_E8_tool_arg_reject_arms_sticky_when_enabled():
    assert _dispatch_and_read_sticky(True) == STRONG


def test_E8_tool_arg_reject_no_write_when_disabled():
    # Non-vacuity (Fix 5b gate): at default the catch site must NOT mutate instance state.
    assert _dispatch_and_read_sticky(False) is None


# ── E9 / E10 / E11: sticky arm + clear observable contract at decide() ─────────

def test_E9_E10_E11_sticky_arm_and_clear_reenable_weak_tiering():
    # A sticky instance (the target of the E8/E9 escalation writes: routed_tier='strong')
    # short-circuits decide() to strong; clearing routed_tier — the reset performed at the
    # compression boundary (core.py) and on lifecycle reuse (lifecycle_manager.py) — must
    # re-enable weak tiering, which is the entire purpose of those resets.
    pool = _pool()
    inst = _instance(agent_class='Compressor', routed_tier=STRONG)
    d_sticky = decide(inst, [_user('hi')], pool)
    assert d_sticky.tier == STRONG and d_sticky.reason == 'sticky'

    inst.routed_tier = None  # the E10/E11 reset
    d_fresh = decide(inst, [_user('hi')], pool)
    assert d_fresh.tier == WEAK and d_fresh.reason == 'score'
