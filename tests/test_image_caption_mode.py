"""Tests for the image caption mode feature (auto/always/off) and the image token
estimation fix.

Covers:
  1. Mode gating in ``APIRouter.caption_images()`` — with a mocked vision endpoint and
     mocked pool settings, no live LLM / HTTP.
  2. Token estimation in ``get_message_stats()`` — structured image items (file-path and
     base64) are counted via the dimension-aware estimate_image_tokens() (unreadable refs
     fall back to IMAGE_TOKEN_ESTIMATE), and the LRU cache key folds in an image fingerprint
     so same-text/different-image messages do not collide.
  3. Settings plumbing — PoolSettings round-trip + config handler validation.

All tests are self-contained (no LLM or API server required).
"""

import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_instance import PoolSettings
from agent_cascade.api_router import APIRouter
from agent_cascade.api_router_pkg.endpoints import APIEndpoint
from agent_cascade.llm.schema import USER, ContentItem, Message

# ── Shared router helper (isolated config dir, no persistence side effects) ─────
# NOTE: APIRouter.__init__ prefers the AGENT_CASCADE_TEST_CONFIG_DIR env var over the
# config_dir argument (router.py). conftest sets a SESSION-WIDE value for that env var, so
# every router would otherwise share one api_endpoints.json and contaminate each other via
# add_endpoint()/_save() → _load(). We therefore override the env var with a UNIQUE dir per
# router (same pattern as tests/test_fallback_compression.py) and restore it afterwards.


def _make_router(pool, default_cfg=None):
    """Build a lightweight APIRouter with its own isolated config dir + a mocked pool."""
    d = tempfile.mkdtemp(prefix='imgcap_mode_')
    orig = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
    os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = d
    cfg = {
        'model': 'default-model',
        'api_base': 'http://localhost:1234/v1',
    }
    if default_cfg:
        cfg.update(default_cfg)
    try:
        router = APIRouter(
            default_llm_cfg=cfg,
            config_dir=d,
        )
    finally:
        if orig is None:
            os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
        else:
            os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = orig
    router._pool = pool
    return router


def _make_pool(mode='auto', instance=None):
    """A mocked pool exposing .settings.image_caption_mode and .get_instance()."""
    pool = MagicMock()
    pool.settings = PoolSettings(image_caption_mode=mode)
    if instance is None:
        pool.get_instance.return_value = None
    else:
        pool.get_instance.return_value = instance
    return pool


def _instance_with_endpoint(api_base, model):
    """A mocked AgentInstance whose _last_endpoint_config points at (api_base, model)."""
    inst = MagicMock()
    inst._last_endpoint_config = {'api_base': api_base, 'model': model}
    return inst


def _msg_with_image(image='media/a.png'):
    """A user message with an uncaptioned image ContentItem plus a text item."""
    return Message(role=USER, content=[ContentItem(image=image), ContentItem(text='look')])


def _vision_endpoint(router, api_base='http://v:8080/v1', model='vision-model'):
    """Register a vision-capable endpoint on the router and return it."""
    ep = APIEndpoint(name='vision', api_base=api_base, model=model, vision_enabled=True)
    router.add_endpoint(ep)
    return ep


# ── 1. Mode gating in caption_images() ────────────────────────────────────────


class TestCaptionModeGating:
    """Exercise the auto/always/off gate at the top of caption_images()."""

    def test_always_captions_even_when_active_endpoint_is_vision(self):
        """always: caption fires even though the active endpoint already has vision."""
        pool = _make_pool(mode='always', instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _vision_endpoint(router)

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            fake_model = MagicMock()
            # chat() is a generator; return one final chunk carrying a caption string.
            fake_model.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            mock_gcm.return_value = fake_model
            router.caption_images(messages, agent_type='generalist', instance_name='inst1')

        assert mock_gcm.called, 'always mode must fire a caption call'
        # The image item should now carry the generated caption.
        img_item = messages[0].content[0]
        assert getattr(img_item, 'caption', None) == 'a cat'

    def test_auto_skips_when_active_endpoint_is_vision(self):
        """auto + vision-capable active endpoint: NO caption call, messages unchanged."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _vision_endpoint(router)

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_images(messages, agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'auto mode must NOT caption when the active endpoint has vision'
        # Messages unchanged — no caption was added.
        img_item = messages[0].content[0]
        assert getattr(img_item, 'caption', None) is None

    def test_auto_skips_when_restored_instance_chain_head_is_vision(self):
        """Regression (todo.md:107): a restored session has no _last_endpoint_config yet.

        The next call will start at the head of the instance's endpoint chain; when that
        endpoint is vision-capable, auto mode must NOT run full captioning.
        """
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        ep = _vision_endpoint(router)
        router.set_agent_priorities('generalist', [ep.id])

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_images(messages, agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'restored session must not caption when its chain-head endpoint has vision'
        assert getattr(messages[0].content[0], 'caption', None) is None

    def test_auto_captions_when_active_endpoint_is_text_only(self):
        """auto + text-only active endpoint: caption fires; '[Image]' placeholders are
        cleared and re-captioned, good existing captions are preserved."""
        # Active endpoint is text-only (vision_enabled=False) but a separate vision
        # endpoint exists in the registry for the caption call to use.
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        router.add_endpoint(
            APIEndpoint(name='text', api_base='http://t:8080/v1', model='text-model', vision_enabled=False))
        _vision_endpoint(router, api_base='http://v:8080/v1', model='vision-model')

        # msg A: image with a placeholder '[Image]' caption (should be re-captioned).
        msg_a = Message(role=USER, content=[ContentItem(image='media/a.png', caption='[Image]')])
        # msg B: image with a good caption (must be preserved, NOT re-captioned).
        msg_b = Message(role=USER, content=[ContentItem(image='media/b.png', caption='a real cat')])

        calls = []

        def fake_chat(*args, **kwargs):
            calls.append(1)
            return iter([[{'role': 'assistant', 'content': 'fresh caption'}]])

        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.side_effect = fake_chat
            router.caption_images([msg_a, msg_b], agent_type='generalist', instance_name='inst1')

        assert calls, 'auto mode must caption when the active endpoint is text-only'
        # Placeholder was cleared and re-captioned with fresh content.
        assert getattr(msg_a.content[0], 'caption', None) == 'fresh caption'
        # Good existing caption preserved (not in the uncaptioned set → untouched).
        assert getattr(msg_b.content[0], 'caption', None) == 'a real cat'

    def test_off_never_captions(self):
        """off: no caption call, messages unchanged."""
        pool = _make_pool(mode='off', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        # No vision endpoint even — but the gate must short-circuit before that matters.
        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_images(messages, agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'off mode must never fire a caption call'
        img_item = messages[0].content[0]
        assert getattr(img_item, 'caption', None) is None

    def test_invalid_mode_behaves_as_auto(self):
        """An invalid/unknown mode value normalizes to 'auto'."""
        # auto + vision active → skip (same as a valid 'auto').
        pool = _make_pool(mode='bogus', instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _vision_endpoint(router)

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_images(messages, agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, "invalid mode must normalize to 'auto' (skip when vision active)"


class TestIsActiveEndpointVision:
    """Unit tests for the _is_active_endpoint_vision() helper's chain-head resolution.

    A missing instance or a missing ``_last_endpoint_config`` resolves the chain head via
    ``get_endpoint_chain``; with no agent priorities that head is the Tier-4 global default
    (not any merely-registered endpoint). An absent ``vision_enabled`` on that default is
    vision-capable (True), matching ``_SEED_DEFAULTS`` and ``_get_any_vision_endpoint``;
    explicit flags are honoured.
    """

    def test_missing_instance_chain_head_default_absent_flag_is_vision_capable(self):
        # No agent priorities → chain head is the bare Tier-4 default (no vision_enabled),
        # not the merely-registered vision endpoint. An absent flag there is vision-capable.
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool)
        _vision_endpoint(router)
        assert router._is_active_endpoint_vision('inst1') is True

    def test_missing_last_endpoint_config_chain_head_default_absent_flag_is_vision_capable(self):
        # No last endpoint and no agent priorities → chain head is the bare Tier-4 default.
        inst = MagicMock()
        inst._last_endpoint_config = None
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        _vision_endpoint(router)
        assert router._is_active_endpoint_vision('inst1') is True

    def test_returns_true_for_chain_head_vision_when_no_last_endpoint(self):
        """No allocated endpoint yet → resolve the chain head (todo.md:107)."""
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        ep = _vision_endpoint(router)
        router.set_agent_priorities('generalist', [ep.id])
        assert router._is_active_endpoint_vision('inst1') is True

    def test_returns_false_for_chain_head_text_only_when_no_last_endpoint(self):
        """Chain head explicitly text-only → caption (explicit flag is trusted)."""
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        ep = APIEndpoint(name='text', api_base='http://t:8080/v1', model='text-model', vision_enabled=False)
        router.add_endpoint(ep)
        router.set_agent_priorities('generalist', [ep.id])
        assert router._is_active_endpoint_vision('inst1') is False

    def test_returns_false_for_registry_mismatch(self):
        # Active endpoint points at a base/model not present in the registry.
        inst = _instance_with_endpoint('http://unknown:9999/v1', 'ghost-model')
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        _vision_endpoint(router)
        assert router._is_active_endpoint_vision('inst1') is False

    def test_returns_false_for_disabled_endpoint(self):
        # Inject directly (bypass add_endpoint/_save) so the disabled flag is preserved
        # deterministically for this unit test.
        inst = _instance_with_endpoint('http://v:8080/v1', 'vision-model')
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        ep = APIEndpoint(name='vision',
                         api_base='http://v:8080/v1',
                         model='vision-model',
                         vision_enabled=True,
                         enabled=False)
        with router._lock:
            router.endpoints[ep.id] = ep
        assert router._is_active_endpoint_vision('inst1') is False

    def test_returns_true_for_matching_vision_endpoint(self):
        inst = _instance_with_endpoint('http://v:8080/v1', 'vision-model')
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        _vision_endpoint(router)
        assert router._is_active_endpoint_vision('inst1') is True

    def test_returns_false_for_matching_text_only_endpoint(self):
        inst = _instance_with_endpoint('http://t:8080/v1', 'text-model')
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        router.add_endpoint(
            APIEndpoint(name='text', api_base='http://t:8080/v1', model='text-model', vision_enabled=False))
        assert router._is_active_endpoint_vision('inst1') is False


# ── 1b. Global default endpoint vision flag (General Settings) ────────────────


class TestGlobalDefaultVision:
    """The Tier-4 global default must honour its explicit ``vision_enabled`` flag.

    A call served by the global default (no matching registered endpoint) is attributed
    to ``default_llm_cfg`` via ``_matches_global_default``. An explicit ``True`` skips
    captioning; an explicit ``False`` forces captions/placeholders; an absent flag defaults
    to vision-capable, matching ``_SEED_DEFAULTS['vision_enabled']`` and
    ``_get_any_vision_endpoint``.
    """

    DEFAULT_BASE = 'http://localhost:1234/v1'
    DEFAULT_MODEL = 'default-model'

    def test_matches_global_default_helper(self):
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool)
        assert router._matches_global_default(
            {'api_base': self.DEFAULT_BASE, 'model': self.DEFAULT_MODEL}) is True
        assert router._matches_global_default(
            {'api_base': 'http://elsewhere:9999/v1', 'model': self.DEFAULT_MODEL}) is False
        assert router._matches_global_default(None) is False

    def test_last_endpoint_matching_global_default_vision_true(self):
        inst = _instance_with_endpoint(self.DEFAULT_BASE, self.DEFAULT_MODEL)
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool, {'vision_enabled': True})
        assert router._is_active_endpoint_vision('inst1') is True

    def test_last_endpoint_matching_global_default_vision_false(self):
        inst = _instance_with_endpoint(self.DEFAULT_BASE, self.DEFAULT_MODEL)
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool, {'vision_enabled': False})
        assert router._is_active_endpoint_vision('inst1') is False

    def test_last_endpoint_matching_global_default_absent_flag_is_vision_capable(self):
        inst = _instance_with_endpoint(self.DEFAULT_BASE, self.DEFAULT_MODEL)
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)  # no explicit vision_enabled → legacy default (True)
        assert router._is_active_endpoint_vision('inst1') is True

    def test_auto_skips_captioning_when_global_default_is_vision(self):
        inst = _instance_with_endpoint(self.DEFAULT_BASE, self.DEFAULT_MODEL)
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool, {'vision_enabled': True})

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_images(messages, agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'auto must not caption when the global default has vision'
        assert getattr(messages[0].content[0], 'caption', None) is None

    def test_auto_captions_when_global_default_is_text_only(self):
        """No vision endpoint exists — uncaptioned images become '[Image]' placeholders."""
        inst = _instance_with_endpoint(self.DEFAULT_BASE, self.DEFAULT_MODEL)
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool, {'vision_enabled': False})

        msg_a = Message(role=USER, content=[ContentItem(image='media/a.png')])
        msg_b = Message(role=USER, content=[ContentItem(image='media/b.png', caption='[Image]')])
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_images([msg_a, msg_b], agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'text-only global default must not be used for captioning'
        assert getattr(msg_a.content[0], 'caption', None) == '[Image]'
        assert getattr(msg_b.content[0], 'caption', None) == '[Image]'

    def test_chain_head_global_default_vision_when_no_last_endpoint(self):
        """Fresh/restored instance resolves the Tier-4 chain head's explicit flag."""
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool, {'vision_enabled': True})
        assert router._is_active_endpoint_vision('inst1') is True

    def test_chain_head_global_default_text_only_when_no_last_endpoint(self):
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool, {'vision_enabled': False})
        assert router._is_active_endpoint_vision('inst1') is False

    def test_chain_head_global_default_absent_flag_is_vision_capable_when_no_last_endpoint(self):
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)  # no explicit vision_enabled → legacy default (True)
        assert router._is_active_endpoint_vision('inst1') is True

    def test_get_any_vision_endpoint_returns_global_default_when_vision(self):
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool, {'vision_enabled': True})
        cfg = router._get_any_vision_endpoint()
        assert cfg is not None
        assert cfg['vision_enabled'] is True
        assert cfg['model'] == self.DEFAULT_MODEL

    def test_get_any_vision_endpoint_absent_flag_defaults_to_vision(self):
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool)
        cfg = router._get_any_vision_endpoint()
        assert cfg is not None and cfg['vision_enabled'] is True

    def test_get_any_vision_endpoint_returns_none_for_text_only_global_default(self):
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool, {'vision_enabled': False})
        assert router._get_any_vision_endpoint() is None

    def test_tier4_chain_carries_vision_flag(self):
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool, {'vision_enabled': False})
        chain = router.get_endpoint_chain('generalist')
        assert chain and chain[-1]['vision_enabled'] is False

        router_vision = _make_router(_make_pool(mode='auto', instance=None), {'vision_enabled': True})
        chain_vision = router_vision.get_endpoint_chain('generalist')
        assert chain_vision and chain_vision[-1]['vision_enabled'] is True


# ── 2. Token estimation for structured image items ────────────────────────────


class TestImageTokenEstimation:
    """get_message_stats() must count every structured image content item via the
    dimension-aware estimator estimate_image_tokens() (file-path and base64 alike), with no
    double counting, and the LRU cache key must fold in an image fingerprint so same-text
    messages with different images do not collide. Unreadable refs (missing files, remote
    URLs) fall back to the flat IMAGE_TOKEN_ESTIMATE; readable images are estimated from their
    pixel dimensions (a 1x1 PNG hits the IMAGE_TOKEN_MIN floor, not 255)."""

    @staticmethod
    def _clear_cache():
        from agent_cascade.utils import utils as U
        if hasattr(U.get_message_stats, '_msg_stats'):
            U.get_message_stats._msg_stats.clear()

    @pytest.fixture(autouse=True)
    def _isolate_cache(self):
        self._clear_cache()
        yield
        self._clear_cache()

    # Valid 1x1 transparent PNG as a base64 data URI (decodable — no filesystem side effect).
    B64_IMAGE = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='

    @staticmethod
    def _rendered_tokens(msg):
        """qwen_count of the exact text extract_text_from_message() renders for `msg` —
        i.e. the placeholder/info-line text portion (shared '(Uploaded ...)' line + one
        '[Image]' marker per image). The flat IMAGE_TOKEN_ESTIMATE is added on top by
        get_message_stats(); this isolates the text portion so we can assert the exact real
        total without hardcoding tokenizer output."""
        from agent_cascade.utils.tokenization_qwen import count_tokens as qwen_count
        from agent_cascade.utils.utils import extract_text_from_message
        return qwen_count(extract_text_from_message(msg, add_upload_info=True))

    def test_file_path_image_counted(self):
        """A file-path image item must be counted via estimate_image_tokens() (plus the rendered
        placeholder text tokens) — NOT 0 as before the fix. A non-existent path is unreadable,
        so it falls back to the flat IMAGE_TOKEN_ESTIMATE."""
        from agent_cascade.utils.utils import estimate_image_tokens, get_message_stats

        img = 'media/a.png'  # non-existent -> unreadable -> IMAGE_TOKEN_ESTIMATE fallback
        text_only = Message(role=USER, content='hello world')
        with_img = Message(role=USER, content=[ContentItem(text='hello world'), ContentItem(image=img)])

        base = get_message_stats(text_only)['tokens']
        total = get_message_stats(with_img)['tokens']
        expected_delta = estimate_image_tokens(img) \
            + self._rendered_tokens(with_img) - self._rendered_tokens(text_only)
        assert total - base == expected_delta, \
            f"file-path image must add {expected_delta} tokens (got delta {total - base})"

    def test_base64_image_item_counted(self):
        """A base64 data-URI structured item is counted via the same structured path using
        estimate_image_tokens() (readable dimensions) — NOT 0, and NOT the flat 255. The 1x1
        fixture hits the IMAGE_TOKEN_MIN floor."""
        from agent_cascade.settings import IMAGE_TOKEN_ESTIMATE
        from agent_cascade.utils.utils import estimate_image_tokens, get_message_stats

        b64 = self.B64_IMAGE
        text_only = Message(role=USER, content='hello world')
        with_b64 = Message(role=USER, content=[ContentItem(text='hello world'), ContentItem(image=b64)])

        base = get_message_stats(text_only)['tokens']
        total = get_message_stats(with_b64)['tokens']
        expected_delta = estimate_image_tokens(b64) \
            + self._rendered_tokens(with_b64) - self._rendered_tokens(text_only)
        assert estimate_image_tokens(b64) < IMAGE_TOKEN_ESTIMATE, \
            'a 1x1 image must estimate below the flat fallback (dimension-aware path is live)'
        assert total - base == expected_delta, \
            f"base64 image item must add {expected_delta} tokens (got delta {total - base})"

    def test_mixed_no_double_count(self):
        """Two structured images (file-path + base64) → each counted exactly once via
        estimate_image_tokens(). The rendered placeholder text is ONE shared '(Uploaded ...)'
        info line plus one '[Image]' marker per image. We assert the exact real total so a
        regression (e.g. dropping to 0 for structured items, or double counting) fails loudly."""
        from agent_cascade.utils.utils import estimate_image_tokens, get_message_stats

        img = 'media/a.png'  # non-existent -> IMAGE_TOKEN_ESTIMATE fallback
        b64 = self.B64_IMAGE  # 1x1 -> IMAGE_TOKEN_MIN floor
        text_only = Message(role=USER, content='hello world')
        mixed = Message(role=USER,
                        content=[
                            ContentItem(text='hello world'),
                            ContentItem(image=img),
                            ContentItem(image=b64),
                        ])

        base = get_message_stats(text_only)['tokens']
        total = get_message_stats(mixed)['tokens']
        # Expected: one estimate per image (file-path fallback + 1x1 floor) + the rendered-text
        # delta of `mixed` over the text-only baseline (which shares the same 'hello world' text).
        expected_delta = estimate_image_tokens(img) + estimate_image_tokens(b64) \
            + self._rendered_tokens(mixed) - self._rendered_tokens(text_only)
        assert total - base == expected_delta, \
            f"two image items must add {expected_delta} tokens (got delta {total - base})"

    def test_lru_cache_key_folds_image_count(self):
        """Two messages with identical text but different image counts must NOT share a
        cache entry — the first call's result must not be returned for the second. The
        multimodal cache key folds in the image-item count (see utils.get_message_stats), so
        the second message gets its own entry instead of reusing the first's."""
        from agent_cascade.utils.utils import estimate_image_tokens, get_message_stats

        one_img = Message(role=USER, content=[ContentItem(text='same text'), ContentItem(image='media/a.png')])
        two_img = Message(
            role=USER,
            content=[ContentItem(text='same text'),
                     ContentItem(image='media/a.png'),
                     ContentItem(image='media/b.png')])

        t_one = get_message_stats(one_img)['tokens']
        t_two = get_message_stats(two_img)['tokens']

        # tokens = qwen_count(rendered) + sum(estimate_image_tokens(ref)) + OVERHEAD. For two
        # same-text messages the delta is estimate_image_tokens(the extra image) +
        # [rendered_tokens(two) - rendered_tokens(one)]. If the cache key did NOT fold in the
        # image count/fingerprint, t_two would reuse t_one's entry and this delta would be 0.
        expected_delta = estimate_image_tokens('media/b.png') \
            + self._rendered_tokens(two_img) - self._rendered_tokens(one_img)
        assert expected_delta > 0, 'test setup: the two messages must render different placeholder text'
        assert t_two - t_one == expected_delta, \
            f"same-text messages with different image counts must not collide " \
            f"(t_one={t_one}, t_two={t_two})"


# ── 3. Settings plumbing ───────────────────────────────────────────────────────


class TestSettingsPlumbing:
    """PoolSettings round-trip and config handler validation for image_caption_mode."""

    def test_from_dict_round_trip(self):
        ps = PoolSettings(image_caption_mode='always')
        d = ps.to_dict()
        assert d['image_caption_mode'] == 'always'
        restored = PoolSettings.from_dict(d)
        assert restored.image_caption_mode == 'always'

    def test_from_dict_missing_key_defaults_to_auto(self):
        d = PoolSettings().to_dict()
        d.pop('image_caption_mode', None)
        ps = PoolSettings.from_dict(d)
        assert ps.image_caption_mode == 'auto'

    def test_default_is_auto(self):
        assert PoolSettings().image_caption_mode == 'auto'

    def _run_handler(self, value):
        from agent_cascade.config_handlers import CONFIG_HANDLERS
        pool = MagicMock()
        pool.settings = PoolSettings(image_caption_mode='auto')
        handler = CONFIG_HANDLERS['image_caption_mode']
        handler({'image_caption_mode': value}, pool, [])
        return pool.settings.image_caption_mode

    def test_handler_valid_values(self):
        for v in ('auto', 'always', 'off'):
            assert self._run_handler(v) == v

    def test_handler_invalid_normalizes_to_auto(self):
        assert self._run_handler('bogus') == 'auto'
        assert self._run_handler(None) == 'auto'
        assert self._run_handler(123) == 'auto'


# ── 4. Caption endpoint list (M2) ──────────────────────────────────────────────


class TestCaptionEndpointList:
    """agent_priorities['caption'] picks the caption endpoint; graceful fallback.

    All cases run mode='always' so the caption call fires regardless of the
    active endpoint's vision, isolating endpoint SELECTION from mode gating.
    """

    def test_caption_list_hit_selects_configured_endpoint(self):
        """A non-empty caption list overrides any-vision selection."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        router.add_endpoint(
            APIEndpoint(name='vision-A', api_base='http://a:8080/v1', model='vision-A', vision_enabled=True))
        ep_b = APIEndpoint(name='caption-B', api_base='http://b:8080/v1', model='caption-B', vision_enabled=True)
        router.add_endpoint(ep_b)
        router.set_agent_priorities('caption', [ep_b.id])

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        used = mock_gcm.call_args[0][0]
        assert used['model'] == 'caption-B', 'caption list must select the configured endpoint'
        assert used['api_base'] == 'http://b:8080/v1'

    def test_caption_list_empty_falls_back_to_any_vision(self):
        """No caption key == today's any-vision behaviour (byte-for-byte)."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        _vision_endpoint(router, api_base='http://v:8080/v1', model='vision-model')

        # Reference: what today's any-vision path resolves to (unchanged fallback).
        expected = router._get_vision_endpoint_for_agent('generalist', instance_name=None)
        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        assert mock_gcm.called, 'empty caption list must fall back to any-vision'
        assert mock_gcm.call_args[0][0]['model'] == expected['model'], \
            "empty caption list must use today's any-vision endpoint"

    def test_caption_list_all_stale_ids_falls_back(self):
        """A caption list whose ids all resolve to nothing degrades to any-vision."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        _vision_endpoint(router, api_base='http://v:8080/v1', model='vision-model')
        # Seed directly to bypass set_agent_priorities validation (stale ids dropped there).
        router.agent_priorities['caption'] = ['gone-1', 'gone-2']

        expected = router._get_vision_endpoint_for_agent('generalist', instance_name=None)
        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        assert mock_gcm.call_args[0][0]['model'] == expected['model'], \
            'all-stale caption list must fall back to any-vision'

    def test_caption_list_drops_stale_id_keeps_valid(self):
        """Stale ids are dropped; the first resolvable entry is used (order honoured)."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        router.add_endpoint(
            APIEndpoint(name='vision-A', api_base='http://a:8080/v1', model='vision-A', vision_enabled=True))
        ep_b = APIEndpoint(name='caption-B', api_base='http://b:8080/v1', model='caption-B', vision_enabled=True)
        router.add_endpoint(ep_b)
        router.agent_priorities['caption'] = ['gone-id', ep_b.id]

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        assert mock_gcm.call_args[0][0]['model'] == 'caption-B', \
            'stale id dropped, valid entry still selected'

    def test_caption_list_drops_disabled_endpoint(self):
        """A disabled endpoint in the caption list is skipped; the next valid entry is used."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        ep_off = APIEndpoint(name='off', api_base='http://off:8080/v1', model='off',
                             vision_enabled=True, enabled=False)
        router.add_endpoint(ep_off)
        ep_b = APIEndpoint(name='caption-B', api_base='http://b:8080/v1', model='caption-B', vision_enabled=True)
        router.add_endpoint(ep_b)
        router.set_agent_priorities('caption', [ep_off.id, ep_b.id])

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        assert mock_gcm.call_args[0][0]['model'] == 'caption-B', \
            'disabled head must be dropped, next valid entry selected'

    def test_caption_list_drops_empty_api_base_endpoint(self):
        """An endpoint with an empty api_base is unresolvable and is skipped."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        ep_nobase = APIEndpoint(name='no-base', api_base='', model='no-base', vision_enabled=True)
        router.add_endpoint(ep_nobase)
        ep_b = APIEndpoint(name='caption-B', api_base='http://b:8080/v1', model='caption-B', vision_enabled=True)
        router.add_endpoint(ep_b)
        router.set_agent_priorities('caption', [ep_nobase.id, ep_b.id])

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        assert mock_gcm.call_args[0][0]['model'] == 'caption-B', \
            'empty-api_base head must be dropped, next valid entry selected'

    def test_caption_list_drops_non_vision_endpoint(self):
        """A non-vision endpoint in the caption list cannot caption and is skipped."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        ep_text = APIEndpoint(name='text-only', api_base='http://t:8080/v1', model='text-only',
                              vision_enabled=False)
        router.add_endpoint(ep_text)
        ep_b = APIEndpoint(name='caption-B', api_base='http://b:8080/v1', model='caption-B', vision_enabled=True)
        router.add_endpoint(ep_b)
        router.set_agent_priorities('caption', [ep_text.id, ep_b.id])

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.return_value = iter([[{'role': 'assistant', 'content': 'a cat'}]])
            router.caption_images(messages, agent_type='generalist')

        assert mock_gcm.call_args[0][0]['model'] == 'caption-B', \
            'non-vision head must be dropped, next valid entry selected'

    def test_breaker_open_on_list_head_degrades_to_image(self):
        """A breaker-open caption endpoint falls through to the '[Image]' placeholder."""
        pool = _make_pool(mode='always')
        router = _make_router(pool)
        ep_b = APIEndpoint(name='caption-B', api_base='http://b:8080/v1', model='caption-B', vision_enabled=True)
        router.add_endpoint(ep_b)
        router.set_agent_priorities('caption', [ep_b.id])

        messages = [_msg_with_image()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm, \
                patch.object(router, '_breaker_is_open', return_value=True):
            router.caption_images(messages, agent_type='generalist')

        assert not mock_gcm.called, 'breaker-open endpoint must not be called'
        assert getattr(messages[0].content[0], 'caption', None) == '[Image]'


class TestCaptionKeyPersistence:
    """The 'caption' pseudo-key persists/normalizes like 'skill_selector' (no backend change)."""

    def test_caption_key_survives_live_save_path(self):
        pool = _make_pool(mode='auto')
        router = _make_router(pool)
        ep = _vision_endpoint(router)
        router.set_agent_priorities('caption', [ep.id])
        # Key passes through as 'caption' (unknown to CANONICAL_AGENT_TYPES), same as skill_selector.
        assert router.get_agent_priorities('caption') == [ep.id]

    def test_caption_key_survives_from_dict(self):
        pool = _make_pool(mode='auto')
        router = _make_router(pool)
        ep = _vision_endpoint(router)
        router.from_dict({
            'endpoints': [ep.to_dict()],
            'agent_priorities': {'caption': [ep.id]},
        })
        assert router.get_agent_priorities('caption') == [ep.id]


# ── Video capability-skip (auto-mode native skip, video_enabled flag) ─────────
# The image tests above pin the image skip; these pin the same gate for video, the
# single source of which is _is_active_endpoint_video (video_enabled, absent == NOT
# capable). When it is True under mode='auto', caption_media discards the modality so
# the raw video item reaches the endpoint; otherwise it captions. See plan_video_support.md §6.1.


def _video_endpoint(router, api_base='http://b:9018/v1', model='basalt-model'):
    """Register a video-capable endpoint (video_enabled=True) and return it."""
    ep = APIEndpoint(name='basalt', api_base=api_base, model=model, vision_enabled=True, video_enabled=True)
    router.add_endpoint(ep)
    return ep


def _msg_with_video(video='media/clip.mp4'):
    """A user message with an uncaptioned video ContentItem plus a text item."""
    return Message(role=USER, content=[ContentItem(video=video), ContentItem(text='watch')])


class TestVideoCapabilitySkip:
    """The mode='auto' native skip for video, driven by _is_active_endpoint_video."""

    def test_active_endpoint_video_true_when_flag_set(self):
        """A video_enabled active endpoint natively handles video (absent-flag asymmetry inverted)."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://b:9018/v1', 'basalt-model'))
        router = _make_router(pool)
        _video_endpoint(router)
        assert router._is_active_endpoint_video('inst1') is True
        assert router._active_endpoint_handles_modality('inst1', 'generalist', 'video') is True

    def test_active_endpoint_video_false_when_flag_absent(self):
        """A vision-only endpoint (video_enabled absent == NOT capable) does NOT handle video → it captions."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _vision_endpoint(router)
        assert router._is_active_endpoint_video('inst1') is False
        assert router._active_endpoint_handles_modality('inst1', 'generalist', 'video') is False

    def test_auto_skips_video_when_active_endpoint_video_enabled(self):
        """auto + video_enabled active endpoint: NO caption call; the raw video item is left untouched."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://b:9018/v1', 'basalt-model'))
        router = _make_router(pool)
        _video_endpoint(router)
        messages = [_msg_with_video()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media(messages, modalities=('video',), agent_type='generalist', instance_name='inst1')
        assert not mock_gcm.called, 'auto mode must NOT caption video when the active endpoint declares video_enabled'
        vid_item = messages[0].content[0]
        assert getattr(vid_item, 'caption', None) is None

    def test_auto_caps_video_when_active_endpoint_not_video(self):
        """auto + a non-video endpoint: the video modality is NOT skipped → it goes to the caption path."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _vision_endpoint(router)
        cap = _video_endpoint(router, api_base='http://c:9099/v1', model='cap-model')  # a video-capable caption endpoint
        router.set_agent_priorities('caption', [cap.id])
        messages = [_msg_with_video()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            fake = MagicMock()
            fake.chat.return_value = iter([[{'role': 'assistant', 'content': 'a clip'}]])
            mock_gcm.return_value = fake
            router.caption_media(messages, modalities=('video',), agent_type='generalist', instance_name='inst1')
        assert mock_gcm.called, 'a non-video active endpoint must send video to the caption path (fallback)'
