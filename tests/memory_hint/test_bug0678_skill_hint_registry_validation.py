"""BUG_0678 Req 1 — skill-hint candidates validated against the live registry.

The keyword matcher index is rebuilt from metadata, but ``SkillManager._rebuild_index``
swallows rebuild exceptions and keeps the previous index over a freshly cleared
``discover()`` registry. A name that left the registry (dir archived between scans) but
survived in the stale index is matched, is not in ``_disabled_names``, and renders as a
loadable ``"Suggested skill:"`` the agent cannot load. ``_filter_unresolvable_skill_names``
drops those candidates at selection time (so cooldown/counts/ledger/telemetry/auto-load
see only survivors — BUG_0660 attribution contract).

Two layers of coverage:
- **Behavior layer** — drive the real helper directly with a stub whose registry omits a
  candidate; both branches (drop / fail-open) exercised.
- **Attribution layer** — drive the real ``_process_job`` so the phantom, given the
  *top* score, is proven never to reach ``bump_skill_hints``, the render text, cooldown
  or per-session counts. Plus a ``SkillManager.__new__`` double so the REAL
  ``get_skill_names()`` body runs against the guard (the only place that happens).

Fail-open is load-bearing: the guard treats a missing attribute, a raise, and an
**empty** result all as "unknown → keep all". A MagicMock-backed ``get_skill_names``
is truthy but ITERATES EMPTY, so only the empty-result branch (not a bare ``if not
registry``) keeps every existing MagicMock test's skill hints. See BUG_0678 plan §6
BUILD NOTE. This guard keys on the REGISTRY, never lesson-file existence (reverted
BUG_0636 lesson; see .agent_lessons/memory-hint-suggested-skill-may-be-lesson-file.md).
"""

import threading
import time
import pytest
from unittest.mock import MagicMock

from agent_cascade.memory_hint.manager import MemoryHintManager
from agent_cascade.skills.manager import SkillManager

REGISTERED = 'registered-skill-0678'
PHANTOM = 'phantom-skill-0678'
INSTANCE = 'bug0678_reg'
SETTINGS = {'skill_suggestions': True, 'skill_threshold': 0.0, 'cooldown_seconds': 0}


# ── Test doubles ──────────────────────────────────────────────────────────────


class _FakeInst:
    def delivered_warnings(self):
        return list(self._tool_warnings)

    def skill_hint_counts(self):
        return dict(self._skill_hint_counts)

    def recently_skill_hinted(self):
        return set(self._recently_skill_hinted)

    def __init__(self):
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


class _StubSkillManager:
    """Matcher double WITHOUT ``get_skill_names`` — mirrors the BUG_0660 stub shape, so
    a pipeline built on it exercises the guard's fail-open-on-missing-attribute branch
    by construction (the hint must still render)."""

    def __init__(self, matches):
        self._matches = list(matches)
        self.bumps = []

    def match_skills(self, query):
        return list(self._matches)

    def get_metrics(self):
        return {}

    def bump_skill_hints(self, names):
        self.bumps.append(list(names))

    def is_skill_disabled(self, name):
        return False


class _StubWithRegistry(_StubSkillManager):
    """Adds ``get_skill_names`` so the guard runs for real. ``raises=True`` exercises the
    fail-open-on-raise branch."""

    def __init__(self, matches, registry, raises=False):
        super().__init__(matches)
        self._registry = registry
        self._raises = raises

    def get_skill_names(self):
        if self._raises:
            raise RuntimeError('registry read failed (test)')
        return list(self._registry)


class _FakePool:
    def __init__(self, inst, skill_manager, telemetry):
        self.llm_cfg = {
            'memory_hint_enabled': True,
            # autoload OFF for these tests: the guard's job is credit/render, not load.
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


def _mgr(sm):
    return MemoryHintManager(_FakePool(_FakeInst(), sm, _RecordingTelemetry()))


def _filter(names, sm):
    """Behavior-layer entry: the guard helper is pure (no instance state), so it can be
    driven directly with any double."""
    return _mgr(sm)._filter_unresolvable_skill_names(list(names), sm)


# ── Behavior layer: drop branch + case-insensitivity ──────────────────────────


def test_guard_drops_candidate_missing_from_registry():
    # RED pre-fix: the helper does not exist → AttributeError.
    out = _filter([REGISTERED, PHANTOM], _StubWithRegistry([], [REGISTERED]))
    assert out == [REGISTERED]


def test_guard_keeps_case_insensitive_match():
    # Registry key exact-case; candidate lowercased — both must survive.
    out = _filter(['registered-skill-0678'], _StubWithRegistry([], ['Registered-Skill-0678']))
    assert out == ['registered-skill-0678']


def test_guard_all_registered_is_identity():
    # Inertness: every candidate registered → list returned unchanged (same order).
    names = [REGISTERED, 'another-skill', 'third-skill']
    out = _filter(names, _StubWithRegistry([], list(names)))
    assert out == names


# ── Behavior layer: three-way fail-open (all must keep every candidate) ───────


def test_guard_fail_open_missing_attribute():
    sm = _StubSkillManager([])          # no get_skill_names at all
    assert not hasattr(sm, 'get_skill_names')
    assert _filter([REGISTERED, PHANTOM], sm) == [REGISTERED, PHANTOM]


def test_guard_fail_open_on_raise():
    sm = _StubWithRegistry([], [REGISTERED], raises=True)
    assert _filter([REGISTERED, PHANTOM], sm) == [REGISTERED, PHANTOM]


def test_guard_fail_open_on_empty_registry():
    # Load-bearing: MagicMock().get_skill_names() iterates empty but is truthy. A
    # bare `if not registry` guard would wrongly DROP everything here; the
    # empty-after-build check keeps all.
    sm = _StubWithRegistry([], [])
    assert _filter([REGISTERED, PHANTOM], sm) == [REGISTERED, PHANTOM]


def test_guard_fail_open_on_magicmock_registry_iterating_empty():
    # The exact shape of the ~13 MagicMock sites in the existing suite.
    sm = MagicMock()                    # get_skill_names() -> truthy, iterates empty
    assert list(sm.get_skill_names()) == []
    assert _filter([REGISTERED, PHANTOM], sm) == [REGISTERED, PHANTOM]


# ── Attribution layer: phantom never credited / rendered (end-to-end) ─────────


def _run_job(sm, job_turn=1):
    inst = _FakeInst()
    rec = _RecordingTelemetry()
    pool = _FakePool(inst, sm, rec)
    mgr = MemoryHintManager(pool)
    mgr._process_job({
        'instance_name': INSTANCE,
        'query': 'alpha beta gamma delta',
        'agent_class': 'test_agent',
        'submitted_at': time.monotonic(),
        'turn': job_turn,
    })
    return mgr, inst, sm, rec, pool


def test_pipeline_phantom_never_credited_or_rendered():
    """The phantom is given the TOP score so, pre-fix, it would be the rendered and
    credited top-1. Post-fix the guard drops it and the registered skill takes the slot.
    RED pre-fix (phantom credited, no guard)."""
    # PHANTOM first (higher score), REGISTERED second.
    sm = _StubWithRegistry([(PHANTOM, 0.80), (REGISTERED, 0.70)], [REGISTERED])
    _, inst, _, rec, pool = _run_job(sm)

    assert len(inst.delivered_warnings()) == 1
    hint = inst.delivered_warnings()[0]
    assert f'Suggested skill: {REGISTERED}' in hint
    assert PHANTOM not in hint, 'unregistered phantom must never render'

    # Gate-4 ledger + per-session counts + cooldown see only the registered skill.
    assert inst.skill_hint_counts() == {REGISTERED: 1}
    assert REGISTERED in inst.recently_skill_hinted()
    assert PHANTOM not in inst.recently_skill_hinted()
    assert [n for call in sm.bumps for n in call] == [REGISTERED]
    assert pool.inject_calls == []          # autoload disabled here

    # Telemetry layer (plan §5.3): the recorded skill count and skill_names see ONLY the
    # registered skill — a dropped phantom is never counted nor named. Discriminating:
    # pre-fix (no guard) n_skills would be 2 and PHANTOM would appear in skill_names.
    assert rec.hints and rec.hints[0][3] == 1, 'telemetry n_skills must exclude phantom'
    assert PHANTOM not in (rec.hinted_names[0] or [])


def test_pipeline_all_registered_inert():
    """Discriminating inertness control: same shape, but both names registered → the
    guard must not fire and the top-1 (PHANTOM-named-but-registered) renders/credits as
    it did pre-fix."""
    sm = _StubWithRegistry([(PHANTOM, 0.80), (REGISTERED, 0.70)], [PHANTOM, REGISTERED])
    _mgr_, inst, sm, rec, pool = _run_job(sm)

    assert len(inst.delivered_warnings()) == 1
    assert f'Suggested skill: {PHANTOM}' in inst.delivered_warnings()[0]
    assert inst.skill_hint_counts() == {PHANTOM: 1}
    assert [n for call in sm.bumps for n in call] == [PHANTOM]


@pytest.mark.blackbox_exempt('JWB: registry/candidate divergence is irreducible — PHANTOM as top-scored candidate requires stubbing _keyword_match_with_stats regardless of seeding (make_hermetic_skill_manager is a public producer for a registry without __init__ I/O)')
def test_pipeline_real_skill_manager_registry_path():
    """Exercises the REAL ``SkillManager.get_skill_names()`` body (registry keys under
    ``_write_lock``) against the guard — the only place that method's real code runs in
    the hint path. Matcher is stubbed so the candidate list is fixed."""
    inst = _FakeInst()
    rec = _RecordingTelemetry()

    real_sm = SkillManager.__new__(SkillManager)   # bypass __init__; no production I/O
    real_sm._write_lock = threading.RLock()
    real_sm._skills_registry = {REGISTERED: {'name': REGISTERED}}   # phantom absent
    real_sm._matcher = None          # content gate fails open (no _field_index)
    real_sm._disabled_names = set()
    # Force a fixed candidate list: PHANTOM top-scored, REGISTERED second.
    real_sm._keyword_match_with_stats = lambda q: ([(PHANTOM, 0.80), (REGISTERED, 0.70)], 5, 5)
    real_sm.get_metrics = lambda: {}
    real_sm.is_skill_disabled = lambda name: False
    real_sm.bump_skill_hints = lambda names: None

    pool = _FakePool(inst, real_sm, rec)
    mgr = MemoryHintManager(pool)
    mgr._process_job({
        'instance_name': INSTANCE,
        'query': 'alpha beta gamma delta',
        'agent_class': 'test_agent',
        'submitted_at': time.monotonic(),
        'turn': 1,
    })

    assert len(inst.delivered_warnings()) == 1
    assert f'Suggested skill: {REGISTERED}' in inst.delivered_warnings()[0]
    assert PHANTOM not in inst.delivered_warnings()[0]
    assert inst.skill_hint_counts() == {REGISTERED: 1}
