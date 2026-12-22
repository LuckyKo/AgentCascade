"""BUG_0678 Req 2 — meta-phase suppression of skill suggestions.

Auto-skill reflection is injected IN-LOOP (engine/auto_skill.py), so its turns reach
the memory-hint submit hook and the keyword corpus — fed skill-name-dense prose about
PRIOR work — returns vocabulary-adjacent but actionless matches. `_match_skills_for_hint`
now early-returns ``[]`` when ``inst._auto_skill_proposed`` is truthy. Placed AFTER the
adaptive-floor EWMA feed so the floor still sees the turn (the feed-on-every-matched-job
contract); SKILLS ONLY (memory sub-pipeline untouched).

Coverage layers (see three-layer-proof-for-a-new-behavior-flag):
- Wiring layer (discriminating pair): the SAME matcher stub, ONLY the flag differs →
  proves the flag is the discriminator, not fixture luck. RED pre-fix (flag ignored).
- Bookkeeping layer: on a suppressed turn ``bump_skill_hints`` is never called and
  ``_skill_hint_counts`` / ``_recently_skill_hinted`` stay empty.
- Memory path untouched: a memory hint still renders on a suppressed turn (skills-only).

The flag is reset on instance reuse/recall (run_agent_unified.py / lifecycle_manager.py);
that leak-safety contract is pinned by tests/test_recall_auto_skill_reset.py (in scope).
"""

import threading
import time

from agent_cascade.memory_hint.manager import MemoryHintManager

TOP = 'meta-phase-target-skill'
MEM_PATH = 'some-hub/bug0678-memory.md'
MEM_DISPLAY = 'bug0678-memory.md'
INSTANCE = 'bug0678_meta'


class _FakeInst:
    def __init__(self, auto_skill_proposed=False):
        self.instance_name = INSTANCE
        self.agent_class = 'test_agent'
        self.state = 'RUNNING'
        self._compression_lock = threading.RLock()
        self._tool_warnings = []
        self._memories_read = set()
        self._recently_hinted = {}
        self._last_memory_hint_turn = -1
        self._recently_skill_hinted = {}
        self._last_skill_hint_turn = -1
        self._skill_hint_counts = {}
        self._loaded_skill_names = []
        # The discriminator. getattr(..., False) default makes a MISSING attribute
        # (SimpleNamespace / older instances) behave like a normal turn (inert).
        if auto_skill_proposed:
            self._auto_skill_proposed = True


class _StubSkillManager:
    """Matcher double. `registry` drives the (inert) Req-1 guard so it does NOT
    interfere with the Req-2 assertion — all candidates are registered here."""

    def __init__(self, matches, registry=None):
        self._matches = list(matches)
        self._registry = list(registry) if registry is not None else [n for n, _ in matches]
        self.bumps = []

    def match_skills(self, query):
        return list(self._matches)

    def get_metrics(self):
        return {}

    def bump_skill_hints(self, names):
        self.bumps.append(list(names))

    def is_skill_disabled(self, name):
        return False


class _RecordingTelemetry:
    def __init__(self):
        self.hints = []
        self.hinted_names = []

    def record_hint(self, instance_name, agent_class, n_memories, n_skills, char_count,
                    skill_names=None):
        self.hints.append((instance_name, agent_class, n_memories, n_skills, char_count))
        self.hinted_names.append(skill_names)

    def record_memory_actioned(self, rel_path):  # pragma: no cover - not exercised
        pass


class _FakePool:
    def __init__(self, inst, skill_manager, telemetry):
        self.llm_cfg = {
            'memory_hint_enabled': True,
            'memory_hint_skill_autoload_enabled': False,
        }
        self.skill_manager = skill_manager
        self.telemetry = telemetry
        self._inst = inst
        self.inject_calls = []

    def get_instance(self, name):
        return self._inst if name == self._inst.instance_name else None

    def inject_skill(self, agent_name, skill_name, agent_selected=False):
        self.inject_calls.append((agent_name, skill_name, agent_selected))
        return 'injected', True


SETTINGS = {'skill_suggestions': True, 'skill_threshold': 0.0, 'cooldown_seconds': 0}


def _match(inst, matches):
    """Behavior/wiring layer: drive the real `_match_skills_for_hint` with a fixed
    matcher result. Fresh manager per call so the adaptive-floor EWMA state starts
    identical — the flag is then the ONLY difference between the arms."""
    sm = _StubSkillManager(matches)
    pool = _FakePool(inst, sm, _RecordingTelemetry())
    mgr = MemoryHintManager(pool)
    return mgr._match_skills_for_hint({'instance_name': INSTANCE, 'query': 'alpha beta'},
                                      SETTINGS, inst)


# ── Wiring layer: discriminating pair — same fixture, ONLY the flag differs ────


def test_meta_phase_flag_returns_empty():
    # RED pre-fix: an unfixed _match_skills_for_hint returns the skill.
    inst = _FakeInst(auto_skill_proposed=True)
    assert _match(inst, [(TOP, 0.80)]) == []


def test_normal_turn_returns_skill_same_fixture():
    inst = _FakeInst(auto_skill_proposed=False)
    assert _match(inst, [(TOP, 0.80)]) == [TOP]


def test_missing_attribute_defaults_to_normal_turn():
    # getattr(inst, '_auto_skill_proposed', False) default: an instance that never
    # declares the attribute (older double / SimpleNamespace) must NOT be suppressed.
    from types import SimpleNamespace
    inst = SimpleNamespace(instance_name=INSTANCE,
                           _compression_lock=threading.RLock(),
                           _loaded_skill_names=[], _recently_skill_hinted={})
    assert not hasattr(inst, '_auto_skill_proposed')
    assert _match(inst, [(TOP, 0.80)]) == [TOP]


def test_meta_phase_ewma_floor_still_fed():
    """The suppression is placed AFTER _update_skill_floor: the adaptive floor must
    still observe the (suppressed) turn's top-1 score. A return placed above the feed
    would starve it — this pins that it is not."""
    inst = _FakeInst(auto_skill_proposed=True)
    sm = _StubSkillManager([(TOP, 0.80)])
    pool = _FakePool(inst, sm, _RecordingTelemetry())
    mgr = MemoryHintManager(pool)
    # Snapshot the floor before, drive one suppressed turn, confirm the floor state
    # object was touched (EWMA moved off its seed for a high top1 feed).
    with mgr._skill_floor_lock:
        before = mgr._skill_adaptive_floor
    out = mgr._match_skills_for_hint({'instance_name': INSTANCE, 'query': 'alpha beta'},
                                     SETTINGS, inst)
    assert out == []
    with mgr._skill_floor_lock:
        after = mgr._skill_adaptive_floor
    # n_in_vocab=0 (fallback path) ⇒ norm = top1 pass-through ⇒ the EWMA moves toward
    # 0.80, so the floor must have RISEN. This fails if the return skipped the feed.
    assert after > before


# ── Bookkeeping layer: no credits on a suppressed turn ────────────────────────


def _run_job(auto_skill_proposed, skill_matches, memory_bare=None, memory_display=None):
    inst = _FakeInst(auto_skill_proposed=auto_skill_proposed)
    rec = _RecordingTelemetry()
    sm = _StubSkillManager(skill_matches)
    pool = _FakePool(inst, sm, rec)
    mgr = MemoryHintManager(pool)
    if memory_bare is not None:
        # Stub the (separate) memory sub-pipeline so the memory-unchanged assertion
        # does not depend on vault state; skills stay under the real gate.
        mgr._match_memories = lambda job, settings, inst: (list(memory_bare), list(memory_display))
    mgr._process_job({
        'instance_name': INSTANCE,
        'query': 'alpha beta gamma',
        'agent_class': 'test_agent',
        'submitted_at': time.monotonic(),
        'turn': 1,
    })
    return inst, sm, rec


def test_meta_phase_credits_nothing():
    # RED pre-fix: an unfixed pipeline delivers+credits the skill on a meta-phase turn.
    inst, sm, rec = _run_job(True, [(TOP, 0.80)])
    assert inst._skill_hint_counts == {}
    assert inst._recently_skill_hinted == {}
    assert sm.bumps == []
    assert rec.hints == []


def test_normal_turn_credits_top1_same_fixture():
    inst, sm, rec = _run_job(False, [(TOP, 0.80)])
    assert inst._skill_hint_counts == {TOP: 1}
    assert TOP in inst._recently_skill_hinted
    assert [n for call in sm.bumps for n in call] == [TOP]
    assert len(rec.hints) == 1


# ── Memory path untouched on a suppressed turn (skills only) ──────────────────


def test_memory_hint_still_delivered_on_meta_phase():
    """SKILLS ONLY: a memory hint must still reach the agent during reflection even
    though the skill suggestion is suppressed. The delivered warning contains the
    memory display path but NOT 'Suggested skill'."""
    inst, sm, rec = _run_job(True, [(TOP, 0.80)],
                             memory_bare=[MEM_PATH], memory_display=[MEM_DISPLAY])
    assert sm.bumps == [], 'skill ledger must not be touched'
    assert inst._skill_hint_counts == {}
    assert len(inst._tool_warnings) == 1, 'memory hint must still be delivered'
    hint = inst._tool_warnings[0]
    assert MEM_DISPLAY in hint
    assert 'Suggested skill' not in hint, 'skill suggestion must be suppressed'
