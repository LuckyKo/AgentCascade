"""Tests for BUG_0572 — per-agent-class ``auto_load_skills`` (always-load skill list).

Covers the full surface the feature touches:
  * the REAL pool accessors (``get_ui_auto_load_skills_for_agent`` / ``set_ui_auto_load_skills``)
  * the config handler's name-filtering / clear / non-dict robustness
  * the model-rebuild save-shape (sibling-key preservation + present-but-empty round-trip)
  * the expanded ``_inject_self_augmentation_skill`` (per-class on/off via the shared accessor)
  * the read-side broadcast (``build_pool_settings_snapshot``)

Quality bar guarded here (plan §7): single source of truth for the always-load list
(``get_ui_auto_load_skills_for_agent``), Self-Augmentation demoted to a default-ON list
member (``DEFAULT_AUTO_LOAD_SKILLS``), no sibling-key wipe on save.
"""
import json

import pytest
from unittest.mock import MagicMock

from agent_cascade.settings import DEFAULT_AUTO_LOAD_SKILLS
from agent_cascade.llm.schema import Message, SYSTEM


# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------

def _build_pool(config_dir):
    """Build a real AgentPool whose pool_settings.json lives under ``config_dir``."""
    from agent_cascade.agent_pool import AgentPool
    from agent_cascade.api_router import APIRouter

    api_router = APIRouter(default_llm_cfg={'max_parallel_agents': 1}, config_dir=str(config_dir))
    om = MagicMock()
    om.extra_work_folders_ro = []
    om.extra_work_folders_rw = []
    return AgentPool(
        llm_cfg={'max_parallel_agents': 1},
        agents_dir=str(config_dir / 'agents'),
        workspace_dir=str(config_dir),
        api_router=api_router,
        operation_manager=om,
    )


def _stop_pool(pool):
    try:
        pool._idle.stop()
    except Exception:
        pass


@pytest.fixture
def real_pool(tmp_path):
    config_dir = tmp_path / 'config'
    config_dir.mkdir(parents=True, exist_ok=True)
    pool = _build_pool(config_dir)
    yield pool
    _stop_pool(pool)


class _FakeSkillManager:
    """Records which skill names are requested; returns a body only for known names."""

    def __init__(self, names):
        self._names = set(names)
        self.calls = []

    def get_skill_names(self):
        return list(self._names)

    def _ensure_discovered(self):
        return None

    def load_full_instructions(self, name):
        self.calls.append(name)
        return f'INSTRUCTIONS[{name}]' if name in self._names else None


class _RecordingPool:
    """Minimal pool double for the config handler: records set_ui_auto_load_skills calls."""

    def __init__(self, known_skills, skill_manager=True):
        self._ui_auto_load_skills = {}
        self._set_calls = []
        if skill_manager:
            self.skill_manager = _FakeSkillManager(known_skills)
        # else: no skill_manager attribute → handler must skip name-filtering (robustness)

    def set_ui_auto_load_skills(self, d=None):
        self._ui_auto_load_skills = dict(d) if d else {}
        self._set_calls.append(dict(self._ui_auto_load_skills))


def _handle(ui_cfg, pool):
    from agent_cascade.config_handlers import _handle_auto_load_skills
    _handle_auto_load_skills(ui_cfg, pool, agents=[])


class _FakeSettings:
    default_load_skill_mode = 'AUTO'


class _InjectPool:
    """Pool double for the injector: returns a fixed always-load list via the accessor."""

    def __init__(self, always_names, sm):
        self.settings = _FakeSettings()
        self.skill_manager = sm
        self.telemetry = None
        self._always = always_names

    def get_ui_auto_load_skills_for_agent(self, agent_class):
        return list(self._always)


def _fake_sysmsg(agent_class):
    """A Message used directly as the system message (the injector accepts a Message)."""
    msg = Message(role=SYSTEM, content='You are a test agent.')
    msg.agent_class = agent_class
    msg._loaded_skill_names = []
    msg.conversation = []
    return msg


# ---------------------------------------------------------------------------
# Accessor semantics (real pool)
# ---------------------------------------------------------------------------

class TestAccessor:
    def test_absent_class_returns_default(self, real_pool):
        # No per-class override → the global default (self-augmentation on by default).
        assert real_pool.get_ui_auto_load_skills_for_agent('coder') == DEFAULT_AUTO_LOAD_SKILLS
        assert 'self-augmentation' in DEFAULT_AUTO_LOAD_SKILLS

    def test_present_list_returned(self, real_pool):
        real_pool.set_ui_auto_load_skills({'coder': ['skill-x']})
        assert real_pool.get_ui_auto_load_skills_for_agent('coder') == ['skill-x']

    def test_present_empty_list_is_not_default(self, real_pool):
        # Present-but-empty means "nothing always-loaded" — NOT replaced by the default.
        real_pool.set_ui_auto_load_skills({'writer': []})
        assert real_pool.get_ui_auto_load_skills_for_agent('writer') == []

    def test_other_class_still_defaults(self, real_pool):
        real_pool.set_ui_auto_load_skills({'coder': ['skill-x']})
        # writer has no override → falls back to the default (no skill-x leak).
        assert 'skill-x' not in real_pool.get_ui_auto_load_skills_for_agent('writer')

    def test_key_normalization(self, real_pool):
        # A UI map keyed by display name ('Coder') must resolve for the 'coder' token.
        real_pool.set_ui_auto_load_skills({'Coder': ['skill-x']})
        assert real_pool.get_ui_auto_load_skills_for_agent('coder') == ['skill-x']

    def test_set_none_clears(self, real_pool):
        real_pool.set_ui_auto_load_skills({'coder': ['skill-x']})
        real_pool.set_ui_auto_load_skills(None)
        assert real_pool.get_ui_auto_load_skills_for_agent('coder') == DEFAULT_AUTO_LOAD_SKILLS


# ---------------------------------------------------------------------------
# Config handler (name filtering / clear / robustness)
# ---------------------------------------------------------------------------

class TestHandler:
    def test_filters_unknown_names(self):
        pool = _RecordingPool(known_skills={'real-skill'})
        _handle({'auto_load_skills': {'coder': ['real-skill', 'fake-skill']}}, pool)
        assert pool._ui_auto_load_skills == {'coder': ['real-skill']}

    def test_empty_clears(self):
        pool = _RecordingPool(known_skills={'real-skill'})
        _handle({'auto_load_skills': {}}, pool)
        assert pool._ui_auto_load_skills == {}

    def test_non_dict_ignored(self):
        pool = _RecordingPool(known_skills={'real-skill'})
        _handle({'auto_load_skills': 'oops'}, pool)
        assert pool._set_calls == []  # no write happened

    def test_missing_key_is_noop(self):
        pool = _RecordingPool(known_skills={'real-skill'})
        _handle({}, pool)
        assert pool._set_calls == []

    def test_dedup_preserves_order(self):
        pool = _RecordingPool(known_skills={'a', 'b'})
        _handle({'auto_load_skills': {'coder': ['b', 'a', 'b']}}, pool)
        assert pool._ui_auto_load_skills == {'coder': ['b', 'a']}

    def test_no_skill_manager_persists_as_is(self):
        # A pool without a skill_manager skips name-filtering (must not crash / drop all).
        pool = _RecordingPool(known_skills=None, skill_manager=False)
        _handle({'auto_load_skills': {'coder': ['whatever']}}, pool)
        assert pool._ui_auto_load_skills == {'coder': ['whatever']}


# ---------------------------------------------------------------------------
# Save-shape (model-rebuild anti-wipe proof)
# ---------------------------------------------------------------------------

class TestSaveShape:
    def test_sibling_keys_survive_save(self, real_pool):
        pool = real_pool
        pool.set_ui_disabled_tools({'coder': ['some-tool']})   # a sibling extra key
        pool.set_ui_auto_load_skills({'coder': ['skill-x']})
        pool._save_pool_settings()
        with open(pool._pool_settings_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        assert data['auto_load_skills'] == {'coder': ['skill-x']}
        assert data['disabled_tools'] == {'coder': ['some-tool']}  # sibling NOT wiped

    def test_present_empty_per_class_round_trips(self, tmp_path):
        # A deliberate {'writer': []} must round-trip as [] (not collapse to the default).
        config_dir = tmp_path / 'config'
        config_dir.mkdir(parents=True, exist_ok=True)
        p1 = _build_pool(config_dir)
        try:
            p1.set_ui_auto_load_skills({'writer': []})
            p1._save_pool_settings()
        finally:
            _stop_pool(p1)
        p2 = _build_pool(config_dir)
        try:
            assert p2.get_ui_auto_load_skills_for_agent('writer') == []
        finally:
            _stop_pool(p2)


# ---------------------------------------------------------------------------
# Injection (per-class on/off via the shared accessor)
# ---------------------------------------------------------------------------

class TestInjection:
    def test_injects_per_class_names(self):
        from agent_cascade.engine.helpers import _inject_self_augmentation_skill
        sm = _FakeSkillManager({'self-augmentation', 'x'})
        pool = _InjectPool(['self-augmentation', 'x'], sm)
        msg = _fake_sysmsg('coder')
        assert _inject_self_augmentation_skill(pool, msg) is True
        # It asked for EXACTLY the per-class names (single source = the accessor).
        assert set(sm.calls) == {'self-augmentation', 'x'}
        assert 'INSTRUCTIONS[self-augmentation]' in msg.content
        assert 'INSTRUCTIONS[x]' in msg.content

    def test_self_aug_off_injects_nothing(self):
        from agent_cascade.engine.helpers import _inject_self_augmentation_skill
        sm = _FakeSkillManager({'self-augmentation'})
        pool = _InjectPool([], sm)  # this class has no always-load skills
        msg = _fake_sysmsg('writer')
        assert _inject_self_augmentation_skill(pool, msg) is False
        assert sm.calls == []
        assert 'INSTRUCTIONS' not in msg.content

    def test_always_load_longer_than_auto_cap_not_truncated(self, real_pool):
        """Finding 2a: the per-call cap (MAX_AUTO_SKILLS_PER_CALL) applies ONLY to AUTO
        keyword-matched skills, never to a configured always-load list. Drives the shared
        _collect_always_load_skills collector that BOTH the system_agent fresh-child path
        (engine/system_agent.py) and the runner/restore injector use to gather always-load
        skills — so this locks the invariant on the real shared code, not a fake.
        (The separate session ceiling MAX_ACTIVE_SKILLS_PER_SESSION still truncates at
        injection; this test only locks the AUTO per-call cap exemption, not immunity
        from every cap.)"""
        from agent_cascade.settings import MAX_AUTO_SKILLS_PER_CALL
        from agent_cascade.engine.helpers import _collect_always_load_skills

        names = [f'always-{i}' for i in range(MAX_AUTO_SKILLS_PER_CALL + 2)]  # strictly > cap
        real_pool.set_ui_auto_load_skills({'coder': names})
        sm = _FakeSkillManager(names)
        collected = _collect_always_load_skills(real_pool, sm, 'coder')

        # Precondition: the stimulus really fires (list IS longer than the cap it must dodge).
        assert len(names) > MAX_AUTO_SKILLS_PER_CALL
        # Every always-load entry survives, in order — the AUTO cap did not truncate it.
        assert [n for n, _body in collected] == names
        assert sm.calls == names  # each name was actually loaded, none silently skipped

    def test_per_class_off_and_list_via_shared_collector(self, real_pool):
        """Finding 2b: per-class on/off through the shared collector the system_agent
        fresh-child path consumes at engine/system_agent.py:345 (now delegating to
        _collect_always_load_skills). A class with [] → no always-load skills; a class with a
        list → exactly that list. Both resolve through the REAL pool accessor (the single
        source of truth), not a hard-coded fake, so the map→list semantics are exercised."""
        from agent_cascade.engine.helpers import _collect_always_load_skills

        # Explicit "none" for writer → nothing loads, and the skill manager is never consulted.
        real_pool.set_ui_auto_load_skills({'writer': []})
        sm_off = _FakeSkillManager({'self-augmentation'})
        assert _collect_always_load_skills(real_pool, sm_off, 'writer') == []
        assert sm_off.calls == []

        # Explicit list for coder → exactly that list (self-augmentation is NOT force-added).
        real_pool.set_ui_auto_load_skills({'coder': ['x', 'y']})
        sm_on = _FakeSkillManager({'x', 'y'})
        collected = _collect_always_load_skills(real_pool, sm_on, 'coder')
        assert [n for n, _body in collected] == ['x', 'y']


# ---------------------------------------------------------------------------
# Broadcast (read-side snapshot seam)
# ---------------------------------------------------------------------------

class TestBroadcast:
    def test_snapshot_reads_live_cache(self, real_pool):
        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
        real_pool.set_ui_auto_load_skills({'coder': ['skill-x']})
        snap = build_pool_settings_snapshot(real_pool)
        assert snap['auto_load_skills'] == {'coder': ['skill-x']}

    def test_snapshot_empty_is_empty_dict(self, real_pool):
        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
        # auto_load_skills is a declared registry setting, so the snapshot always carries the
        # key — with its seed default {} when no per-class overrides are set (the live cache
        # only overrides it when populated, as test_snapshot_reads_live_cache proves).
        snap = build_pool_settings_snapshot(real_pool)
        assert snap['auto_load_skills'] == {}

    def test_snapshot_carries_always_load_default(self, real_pool):
        """Finding 1: the snapshot must carry the server's default always-load list so the UI
        can render what an ABSENT class actually loads (server resolves absent →
        DEFAULT_AUTO_LOAD_SKILLS) instead of showing every checkbox unchecked and letting the
        first toggle silently drop the default. Present with NO overrides set."""
        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
        snap = build_pool_settings_snapshot(real_pool)
        assert snap['auto_load_skills_default'] == list(DEFAULT_AUTO_LOAD_SKILLS)

    def test_snapshot_default_independent_of_overrides(self, real_pool):
        """The default hint is constant regardless of per-class overrides (it describes the
        fallback for unset classes, not the override map)."""
        from agent_cascade.api_integration_pkg.state_builder import build_pool_settings_snapshot
        real_pool.set_ui_auto_load_skills({'coder': ['skill-x']})
        snap = build_pool_settings_snapshot(real_pool)
        assert snap['auto_load_skills_default'] == list(DEFAULT_AUTO_LOAD_SKILLS)
        assert snap['auto_load_skills'] == {'coder': ['skill-x']}


# ---------------------------------------------------------------------------
# Session cap exemption: a class with N always-load skills gets all N
# ---------------------------------------------------------------------------

class TestAlwaysLoadCapExemption:
    def test_cap_helper_keeps_all_protected(self):
        from agent_cascade.engine.helpers import _cap_skill_pairs

        pairs = [(f's{i}', f'body{i}') for i in range(10)] + [('extra', 'x')]
        protected = [f's{i}' for i in range(10)]  # 10 protected > cap 8
        kept = _cap_skill_pairs(pairs, 8, protected)
        assert [n for n, _ in kept] == [f's{i}' for i in range(10)]  # all N, extra dropped

    def test_cap_helper_fills_remaining_budget_with_unprotected(self):
        from agent_cascade.engine.helpers import _cap_skill_pairs

        pairs = [('a', '1'), ('b', '2'), ('c', '3'), ('d', '4'), ('e', '5')]
        kept = _cap_skill_pairs(pairs, 3, ['a'])
        assert [n for n, _ in kept] == ['a', 'b', 'c']  # protected first, rest in order

    def test_cap_helper_legacy_when_no_protected(self):
        from agent_cascade.engine.helpers import _cap_skill_pairs

        pairs = [('x', '1'), ('self-augmentation', '2'), ('y', '3')]
        kept = _cap_skill_pairs(pairs, 2, None)
        assert [n for n, _ in kept] == ['self-augmentation', 'x']

    def test_injection_keeps_all_always_load_above_session_cap(self, monkeypatch):
        import agent_cascade.settings as settings
        from agent_cascade.engine.helpers import _inject_self_augmentation_skill

        monkeypatch.setattr(settings, 'MAX_ACTIVE_SKILLS_PER_SESSION', 8)
        names = ['self-augmentation'] + [f'always-{i}' for i in range(9)]  # 10 > cap 8
        sm = _FakeSkillManager(names)
        pool = _InjectPool(names, sm)
        msg = _fake_sysmsg('gamemaster')
        assert _inject_self_augmentation_skill(pool, msg) is True
        for n in names:
            assert f'INSTRUCTIONS[{n}]' in msg.content, n
