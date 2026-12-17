"""Tests for unified media (image/audio/video) auto-captioning.

Covers the audio+video extension of the image caption pipeline:
  1. Capability-driven gate in ``APIRouter.caption_media()`` — skip when the active
     endpoint already handles the modality; caption the omni Captioner when it does
     not and the item has no caption. ``image_caption_mode`` is the unified gate.
  2. Modality-aware caption-endpoint resolver (``_get_caption_endpoint_cfg``) and the
     Risk R3 absent-flag asymmetry: vision absent == capable, audio/video absent ==
     NOT capable.
  3. The ``qwenvl_oai`` adapter injecting ``[Modality] <caption>`` in the gate-closed
     branch while preserving the byte-for-byte ``[Modality file: <v>]`` fallback.

All tests are self-contained (no LLM or API server required).
"""

import os
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_instance import PoolSettings
from agent_cascade.api_router import APIRouter
from agent_cascade.api_router_pkg.endpoints import APIEndpoint
from agent_cascade.engine.turn_setup import TurnSetupMixin
from agent_cascade.llm.schema import USER, ContentItem, Message


# ── Shared helpers (isolated config dir, mocked pool) — mirrors
# tests/test_image_caption_mode.py so the two suites stay consistent. ──


def _make_router(pool, default_cfg=None):
    """Build a lightweight APIRouter with its own isolated config dir + a mocked pool."""
    d = tempfile.mkdtemp(prefix='media_cap_')
    orig = os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
    os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = d
    cfg = {'model': 'default-model', 'api_base': 'http://localhost:1234/v1'}
    if default_cfg:
        cfg.update(default_cfg)
    try:
        router = APIRouter(default_llm_cfg=cfg, config_dir=d)
    finally:
        if orig is None:
            os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
        else:
            os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = orig
    router._pool = pool
    return router


def _make_pool(mode='auto', instance=None):
    pool = MagicMock()
    pool.settings = PoolSettings(image_caption_mode=mode)
    pool.get_instance.return_value = instance
    return pool


def _instance_with_endpoint(api_base, model):
    inst = MagicMock()
    inst._last_endpoint_config = {'api_base': api_base, 'model': model}
    inst.agent_class = 'generalist'
    return inst


def _endpoint(router, name, api_base, model, vision=False, audio=False, video=False):
    ep = APIEndpoint(
        name=name,
        api_base=api_base,
        model=model,
        vision_enabled=vision,
        audio_enabled=audio,
        video_enabled=video,
    )
    router.add_endpoint(ep)
    return ep


def _msg_with_audio(audio='media/a.mp3', caption=None):
    ci = ContentItem(audio=audio)
    if caption is not None:
        ci.caption = caption
    return Message(role=USER, content=[ci])


def _msg_with_video(video='media/a.mp4', caption=None):
    ci = ContentItem(video=video)
    if caption is not None:
        ci.caption = caption
    return Message(role=USER, content=[ci])


def _fake_chat(caption):
    """Return a side_effect fn for chat_model.chat that yields one final caption chunk."""
    def _f(*args, **kwargs):
        return iter([[{'role': 'assistant', 'content': caption}]])
    return _f


# ── 1. Capability-driven gate in caption_media() ───────────────────────────────


class TestMediaCaptionGate:
    def test_auto_skips_audio_when_active_endpoint_is_audio_capable(self):
        """auto + audio-capable active endpoint: NO caption call; caption stays empty."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://o:8080/v1', 'omni-model'))
        router = _make_router(pool)
        _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model', vision=True, audio=True, video=True)

        messages = [_msg_with_audio()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'auto must NOT caption audio when the active endpoint is audio-capable'
        assert getattr(messages[0].content[0], 'caption', None) is None

    def test_auto_captions_audio_when_gate_closed_and_uncaptioned(self):
        """auto + audio-lacking active endpoint + no caption -> exactly one omni caption call."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        _endpoint(router, 'text', 'http://t:8080/v1', 'text-model')  # active, text-only
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model',
                         vision=True, audio=True, video=True)
        router.set_agent_priorities('caption', [omni.id])

        messages = [_msg_with_audio()]
        calls = []
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            def fake_chat(*args, **kwargs):
                calls.append(1)
                return iter([[{'role': 'assistant', 'content': 'a dog barks'}]])
            mock_gcm.return_value.chat.side_effect = fake_chat
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist', instance_name='inst1')

        assert calls == [1], 'audio gate closed must fire exactly one caption call'
        assert getattr(messages[0].content[0], 'caption', None) == 'a dog barks'

    def test_existing_good_caption_not_recaptioned(self):
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        _endpoint(router, 'text', 'http://t:8080/v1', 'text-model')
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model', audio=True)
        router.set_agent_priorities('caption', [omni.id])

        messages = [_msg_with_audio(caption='a real caption')]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist', instance_name='inst1')
        assert not mock_gcm.called, 'a good existing caption must not be re-captioned'
        assert messages[0].content[0].caption == 'a real caption'

    def test_placeholder_caption_is_recaptioned(self):
        """A prior '[Audio]' failure placeholder is cleared and re-captioned in auto."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        _endpoint(router, 'text', 'http://t:8080/v1', 'text-model')
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model', audio=True)
        router.set_agent_priorities('caption', [omni.id])

        messages = [_msg_with_audio(caption='[Audio]')]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.side_effect = _fake_chat('fresh transcript')
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist', instance_name='inst1')
        assert mock_gcm.called, "auto must re-caption a failed '[Audio]' placeholder"
        assert messages[0].content[0].caption == 'fresh transcript'

    def test_off_never_captions_audio(self):
        pool = _make_pool(mode='off', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        messages = [_msg_with_audio()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist', instance_name='inst1')
        assert not mock_gcm.called, 'off mode must never fire a caption call'
        assert getattr(messages[0].content[0], 'caption', None) is None

    def test_mixed_modalities_caption_only_the_incapable_one(self):
        """A vision-capable but audio-lacking endpoint: images skipped, audio captioned."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _endpoint(router, 'vision', 'http://v:8080/v1', 'vision-model', vision=True, audio=False)
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model',
                         vision=True, audio=True, video=True)
        router.set_agent_priorities('caption', [omni.id])

        messages = [Message(role=USER, content=[ContentItem(image='a.png'), ContentItem(audio='a.mp3')])]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.side_effect = _fake_chat('an audio clip')
            router.caption_media(messages,
                                 modalities={'image', 'audio'},
                                 agent_type='generalist',
                                 instance_name='inst1')
        # Image handled natively (vision active) -> no caption; audio gated -> captioned.
        assert getattr(messages[0].content[0], 'caption', None) is None, 'image must NOT be captioned'
        assert messages[0].content[1].caption == 'an audio clip', 'audio must be captioned'

    def test_unresolved_caption_list_degrades_to_audio_placeholder(self):
        """No resolvable audio caption endpoint -> '[Audio]' placeholder, no HTTP (R9)."""
        pool = _make_pool(mode='auto', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        router.add_endpoint(APIEndpoint(name='text', api_base='http://t:8080/v1',
                                        model='text-model', vision_enabled=False))
        # caption list empty, default has vision/audio/video absent -> audio resolver returns None
        messages = [_msg_with_audio()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist', instance_name='inst1')
        assert not mock_gcm.called, 'no audio-capable endpoint must not fire HTTP'
        assert messages[0].content[0].caption == '[Audio]'


class TestCaptionSkipLoadsNoCaptionModel:
    """BUG_0628 verification pin: a caption-skip turn returns BEFORE any caption-model
    swap machinery. ``_caption_media_group`` / ``get_chat_model`` are the ONLY places a
    caption endpoint model is ever loaded; the gate runs before sticky-slot sync, the
    pre-caption KV guard, and caption-endpoint resolution, so a skip turn has zero swap
    side effects."""

    def test_auto_native_skip_has_zero_caption_swap_side_effects(self):
        """auto + vision-capable active endpoint + image only (audio/video requested but
        absent from the turn) hits BOTH skip logs and must touch nothing."""
        pool = _make_pool(mode='auto',
                          instance=_instance_with_endpoint('http://v:8080/v1', 'vision-model'))
        router = _make_router(pool)
        _endpoint(router, 'vision', 'http://v:8080/v1', 'vision-model', vision=True)
        # Distinct omni caption endpoint — the model a swap would load.
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model',
                         vision=True, audio=True, video=True)
        router.set_agent_priorities('caption', [omni.id])
        messages = [Message(role=USER, content=[ContentItem(image='a.png')])]

        with patch('agent_cascade.llm.get_chat_model') as mock_gcm, \
                patch.object(router, 'sync_sticky_slot') as mock_slot, \
                patch.object(router, '_caption_media_group') as mock_group, \
                patch.object(router, '_get_caption_endpoint_cfg') as mock_cap_cfg, \
                patch.object(router, '_get_media_endpoint_for_agent') as mock_media_cfg, \
                patch('agent_cascade.state_ops.save_instance_state') as mock_save, \
                patch('agent_cascade.state_ops.restore_instance_state') as mock_restore:
            router.caption_media(messages, modalities=('image', 'audio', 'video'),
                                 agent_type='generalist', instance_name='inst1')

        assert not mock_gcm.called, 'skipped captioning must never load the caption model'
        assert not mock_group.called, 'the caption side-call group must not run on a skip'
        assert not mock_slot.called, 'skip must happen before sticky-slot sync'
        assert not mock_cap_cfg.called, 'skip must not resolve a caption endpoint (no swap trigger)'
        assert not mock_media_cfg.called
        assert not mock_save.called and not mock_restore.called, \
            'skip must happen before the pre-caption KV guard'
        assert getattr(messages[0].content[0], 'caption', None) is None
        assert not router._deferred_vram_restores, 'no deferred restore registered on a skip'

    def test_control_incapable_endpoint_does_load_caption_model(self):
        """Control: the same call on a text-only active endpoint DOES reach the caption model,
        proving the harness exercises the production path rather than passing vacuously."""
        pool = _make_pool(mode='auto',
                          instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        _endpoint(router, 'text', 'http://t:8080/v1', 'text-model')  # active, text-only
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model', vision=True)
        router.set_agent_priorities('caption', [omni.id])
        messages = [Message(role=USER, content=[ContentItem(image='a.png')])]

        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            mock_gcm.return_value.chat.side_effect = _fake_chat('a red square')
            router.caption_media(messages, modalities=('image',),
                                 agent_type='generalist', instance_name='inst1')

        assert mock_gcm.called, 'control: an incapable active endpoint must reach the caption model'
        assert messages[0].content[0].caption == 'a red square'


# ── 2. Modality-aware resolver + Risk R3 absent-flag asymmetry ──────────────────


class TestModalityAwareResolver:
    def test_caption_resolver_skips_vision_only_for_audio(self):
        """A vision-only endpoint is NOT chosen for audio; the omni is."""
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool)
        vision_only = _endpoint(router, 'v', 'http://v:8080/v1', 'v-model', vision=True, audio=False)
        router.set_agent_priorities('caption', [vision_only.id])
        assert router._get_caption_endpoint_cfg('generalist', modality='audio') is None, \
            'a vision-only endpoint must not satisfy audio'
        # Adding an audio-capable omni after it wins.
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model',
                         vision=True, audio=True, video=True)
        router.set_agent_priorities('caption', [vision_only.id, omni.id])
        cfg = router._get_caption_endpoint_cfg('generalist', modality='audio')
        assert cfg is not None and cfg['model'] == 'omni-model'

    def test_caption_resolver_image_still_returns_vision_endpoint(self):
        pool = _make_pool(mode='auto', instance=None)
        router = _make_router(pool)
        vision_only = _endpoint(router, 'v', 'http://v:8080/v1', 'v-model', vision=True, audio=False)
        router.set_agent_priorities('caption', [vision_only.id])
        cfg = router._get_caption_endpoint_cfg('generalist', modality='image')
        assert cfg is not None and cfg['model'] == 'v-model'

    def test_active_endpoint_audio_absent_flag_is_not_capable(self):
        """R3: audio absent flag == NOT capable (-> caption). Opposite of vision."""
        inst = MagicMock()
        inst._last_endpoint_config = None
        inst.agent_class = 'generalist'
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)  # bare Tier-4 default, no *_enabled flags
        # Vision absent defaults to capable (True); audio/video absent to NOT capable (False).
        assert router._is_active_endpoint_vision('inst1') is True
        assert router._is_active_endpoint_audio('inst1') is False
        assert router._is_active_endpoint_video('inst1') is False

    def test_active_endpoint_audio_matching_registry_flag_is_trusted(self):
        """Matched-registry audio_enabled flag wins (default False there is dead)."""
        inst = _instance_with_endpoint('http://o:8080/v1', 'omni-model')
        pool = _make_pool(mode='auto', instance=inst)
        router = _make_router(pool)
        _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model', audio=True)
        assert router._is_active_endpoint_audio('inst1') is True
        assert router._is_active_endpoint_video('inst1') is False  # video_enabled default False


# ── 3. Adapter caption-vs-bare-path injection (inspect emitted payload, not reply) ─


class TestAdapterCaptionInjection:
    @staticmethod
    def _adapter():
        from agent_cascade.llm import get_chat_model
        return get_chat_model({
            'model': 'x',
            'api_base': 'http://localhost:9/v1',
            'model_server': 'http://localhost:9/v1',
            'api_key': 'EMPTY',
            'model_type': 'qwenvl_oai',
        })

    def _content_with(self, messages, generate_cfg):
        return self._adapter().convert_messages_to_dicts(messages, generate_cfg=generate_cfg)[0]['content']

    @staticmethod
    def _msg(media_key, value, caption=None):
        ci = ContentItem(**{media_key: value})
        if caption is not None:
            ci.caption = caption
        return [Message(role='user', content=[ci])]

    def test_audio_gate_closed_with_caption_emits_caption(self):
        parts = self._content_with(self._msg('audio', 'data:;base64,AAAA', caption='a bell rings'),
                                   {'audio_enabled': False})
        assert {'type': 'text', 'text': '[Audio] a bell rings'} in parts
        assert 'input_audio' not in [p['type'] for p in parts]

    def test_audio_gate_closed_absent_flag_with_caption(self):
        parts = self._content_with(self._msg('audio', 'data:;base64,AAAA', caption='a bell rings'), None)
        assert {'type': 'text', 'text': '[Audio] a bell rings'} in parts

    def test_audio_gate_closed_no_caption_keeps_bare_path(self):
        """Default-off invariant: no caption -> byte-for-byte [Audio file: <v>]."""
        parts = self._content_with(self._msg('audio', 'data:;base64,AAAA'), None)
        assert {'type': 'text', 'text': '[Audio file: data:;base64,AAAA]'} in parts

    def test_video_gate_closed_with_and_without_caption(self):
        cap = self._content_with(self._msg('video', 'data:video/mp4;base64,BBB', caption='a scene'),
                                 {'video_enabled': False})
        assert {'type': 'text', 'text': '[Video] a scene'} in cap
        noc = self._content_with(self._msg('video', 'data:video/mp4;base64,BBB'), {'video_enabled': False})
        assert {'type': 'text', 'text': '[Video file: data:video/mp4;base64,BBB]'} in noc

    def test_gate_open_emits_real_media_and_ignores_caption(self):
        """Gate OPEN -> input_audio emitted; caption ignored (model sees the media)."""
        parts = self._content_with(self._msg('audio', 'data:;base64,AAAA', caption='ignored'),
                                   {'audio_enabled': True})
        audio = [p for p in parts if p['type'] == 'input_audio']
        assert len(audio) == 1
        assert '[Audio]' not in ' '.join(p.get('text', '') for p in parts)


# ── BUG_0554: caption-before-restore handoff (router side) ─────────────────────


class TestDeferredVramRestoreHandoff:
    """caption_media fires media_gen's deferred VRAM restore on EVERY exit path — after
    captioning, on skips, on exception — so freed VRAM is never stranded."""

    @staticmethod
    def _audio_capturing_router(mode='auto'):
        """Router: auto + text-only active endpoint + omni caption endpoint => audio IS captioned."""
        pool = _make_pool(mode=mode, instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        router = _make_router(pool)
        _endpoint(router, 'text', 'http://t:8080/v1', 'text-model')  # active, text-only
        omni = _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model',
                         vision=True, audio=True, video=True)
        router.set_agent_priorities('caption', [omni.id])
        return router

    def test_caption_completes_before_deferred_restore_fires(self):
        """(a) ordering evidence: caption chat runs, THEN the deferred restore fires."""
        router = self._audio_capturing_router()
        log = []
        router.register_deferred_vram_restore('inst1', lambda: log.append('restore'))
        messages = [_msg_with_audio()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            def fake_chat(*args, **kwargs):
                log.append('caption')
                return iter([[{'role': 'assistant', 'content': 'a dog barks'}]])
            mock_gcm.return_value.chat.side_effect = fake_chat
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist',
                                 instance_name='inst1')
        assert log == ['caption', 'restore'], 'M -> MG -> Cap -> M: restore must follow captioning'
        assert not router._deferred_vram_restores, 'mailbox must be cleared after firing'

    def test_caption_disabled_fires_deferred_restore_immediately(self):
        """(b/c) mode off => no caption model, no stranding: restore fires on the skip path."""
        router = self._audio_capturing_router(mode='off')
        log = []
        router.register_deferred_vram_restore('inst1', lambda: log.append('restore'))
        messages = [_msg_with_audio()]
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media(messages, modalities={'audio'}, agent_type='generalist',
                                 instance_name='inst1')
        assert not mock_gcm.called, 'mode off must not load a caption model'
        assert log == ['restore'], 'skip path must still fire the deferred restore (no stranding)'

    def test_native_modality_skip_fires_deferred_restore(self):
        """(c) auto + audio-capable active endpoint => caption skipped, restore still fires."""
        pool = _make_pool(mode='auto',
                          instance=_instance_with_endpoint('http://o:8080/v1', 'omni-model'))
        router = _make_router(pool)
        _endpoint(router, 'omni', 'http://o:8080/v1', 'omni-model', audio=True)
        log = []
        router.register_deferred_vram_restore('inst1', lambda: log.append('restore'))
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            router.caption_media([_msg_with_audio()], modalities={'audio'},
                                 agent_type='generalist', instance_name='inst1')
        assert not mock_gcm.called
        assert log == ['restore']

    def test_caption_failure_still_fires_deferred_restore(self):
        """(c) caption pass raises => the finally fires the restore, exception propagates."""
        router = self._audio_capturing_router()
        log = []
        router.register_deferred_vram_restore('inst1', lambda: log.append('restore'))
        with patch.object(router, '_caption_media_group',
                          side_effect=RuntimeError('sticky slot sync died')):
            with pytest.raises(RuntimeError):
                router.caption_media([_msg_with_audio()], modalities={'audio'},
                                     agent_type='generalist', instance_name='inst1')
        assert log == ['restore'], 'caption failure must not strand the deferred restore'
        assert not router._deferred_vram_restores

    def test_warrant_matrix(self):
        """caption_restore_deferral_warranted mirrors the caption trigger decision."""
        # auto + text-only active endpoint + omni caption endpoint -> warranted
        router = self._audio_capturing_router()
        assert router.caption_restore_deferral_warranted(
            'inst1', 'audio', agent_type='generalist') is True
        # mode off -> not warranted
        off_router = self._audio_capturing_router(mode='off')
        assert off_router.caption_restore_deferral_warranted(
            'inst1', 'audio', agent_type='generalist') is False
        # auto + audio-capable active endpoint -> native, not warranted
        native = _make_pool(mode='auto',
                            instance=_instance_with_endpoint('http://o:8080/v1', 'omni-model'))
        native_router = _make_router(native)
        _endpoint(native_router, 'omni', 'http://o:8080/v1', 'omni-model', audio=True)
        assert native_router.caption_restore_deferral_warranted(
            'inst1', 'audio', agent_type='generalist') is False
        # no caption endpoint resolvable -> not warranted (placeholder path loads no model)
        bare = _make_pool(mode='always', instance=_instance_with_endpoint('http://t:8080/v1', 'text-model'))
        bare_router = _make_router(bare)
        assert bare_router.caption_restore_deferral_warranted(
            'inst1', 'audio', agent_type='generalist') is False

    def test_trimmed_media_fallback_next_turn_restore(self):
        """(c) Ticket's never-strand invariant, proven: if the media item leaves llm_messages
        before the caption pass runs, _ensure_media_captions never fires for the instance and
        the mailbox closure stays INERT — but the pending _state_label that the deferred
        media_gen save left behind makes the EXISTING next-turn gate _restore_turn_state
        restore the held KV. BUG_0555: that fallback restore now ALSO clears the stale
        mailbox entry (via router.clear_deferred_vram_restore), so a later caption_media()
        cannot fire a redundant multi-GB restore."""
        router = self._audio_capturing_router()
        fired = []
        router.register_deferred_vram_restore('inst1', lambda: fired.append('closure'))

        inst = MagicMock()
        inst._state_label = 'test-model'   # pending label the deferred save left behind
        inst._slot_release = object()      # holds a slot -> restore is permitted
        inst._compression_lock = threading.Lock()
        inst.conversation = [Message(role=USER, content='hi')]

        pool = SimpleNamespace(api_router=router)  # real router -> real mailbox
        ts = TurnSetupMixin()
        ts.pool = pool
        restored = []
        ts._restore_held_slot_state = lambda i, n, label=None: restored.append((n, label))

        ts._restore_turn_state(inst, 'inst1')

        assert restored == [('inst1', None)], \
            'next-turn net must restore the pending label when the caption pass never ran'
        assert fired == [], 'the stale mailbox closure must stay inert (turn setup never fires it)'
        assert not router._deferred_vram_restores, \
            'BUG_0555: the fallback restore must clear the stale mailbox entry (no redundant re-load later)'

    def test_fallback_clear_prevents_redundant_caption_restore(self):
        """BUG_0555 pin 2: after the next-turn fallback restore clears the mailbox entry, a
        LATER caption_media() for the same instance does NOT fire a redundant restore — the
        entry is gone, so _fire_deferred_vram_restore is a no-op (no multi-GB re-load)."""
        router = self._audio_capturing_router()
        fired = []
        router.register_deferred_vram_restore('inst1', lambda: fired.append('closure'))

        # 1) next-turn fallback restore clears the stale entry
        inst = MagicMock()
        inst._state_label = 'test-model'
        inst._slot_release = object()
        inst._compression_lock = threading.Lock()
        inst.conversation = [Message(role=USER, content='hi')]
        ts = TurnSetupMixin()
        ts.pool = SimpleNamespace(api_router=router)
        ts._restore_held_slot_state = lambda i, n, label=None: None
        ts._restore_turn_state(inst, 'inst1')
        assert not router._deferred_vram_restores, 'fallback restore must clear the stale entry'

        # 2) a LATER caption_media for the same instance must NOT fire a redundant restore
        with patch('agent_cascade.llm.get_chat_model') as mock_gcm:
            def fake_chat(*args, **kwargs):
                return iter([[{'role': 'assistant', 'content': 'a dog barks'}]])
            mock_gcm.return_value.chat.side_effect = fake_chat
            router.caption_media([_msg_with_audio()], modalities={'audio'},
                                agent_type='generalist', instance_name='inst1')
        assert fired == [], 'no redundant restore: the cleared entry cannot fire on a later caption'
        assert not router._deferred_vram_restores, 'mailbox stays empty after the no-op caption'
