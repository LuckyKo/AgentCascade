"""BUG_0660 — top-1 skill hint delivery must credit/auto-load ONLY the rendered skill.

``_skill_block`` renders only ``skill_names[0]``; the remaining Gate-4 survivors are
dropped from the hint. These tests pin that every downstream consumer in
``_process_job`` (per-session hint counts, cooldown, ledger ``hints`` bump, telemetry
``record_hint`` / ``hinted_this_session``, auto-load gate, conversion ledger) sees only
the single skill the agent was actually shown.
"""

import threading
import time

from agent_cascade.memory_hint.manager import MemoryHintManager
from agent_cascade.settings import SKILL_CONVERSION_METRIC


TOP = 'top-skill-0660'
DROPPED = 'dropped-skill-0660'
INSTANCE = 'bug0660_instance'


class _FakeInst:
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

    def record_memory_actioned(self, instance_name, rel_path):  # pragma: no cover
        pass


class _StubSkillManager:
    """Plain double: no ``_matcher`` index (content gate fails open), no stats variant."""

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


class _FakePool:
    def __init__(self, inst, skill_manager, telemetry):
        self.llm_cfg = {
            'memory_hint_enabled': True,
            'memory_hint_skill_autoload_enabled': True,
            'memory_hint_skill_autoload_threshold': 1,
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


def _run_job():
    inst = _FakeInst()
    rec = _RecordingTelemetry()
    sm = _StubSkillManager([(TOP, 0.70), (DROPPED, 0.65)])
    pool = _FakePool(inst, sm, rec)
    mgr = MemoryHintManager(pool)
    mgr._process_job({
        'instance_name': INSTANCE,
        'query': 'alpha beta gamma delta',
        'agent_class': 'test_agent',
        'submitted_at': time.monotonic(),
        'turn': 1,
    })
    return mgr, inst, sm, rec, pool


def test_multi_match_hint_credits_only_rendered_top1():
    mgr, inst, sm, rec, pool = _run_job()

    assert len(inst._tool_warnings) == 1
    hint = inst._tool_warnings[0]
    assert f'Suggested skill: {TOP}' in hint
    assert DROPPED not in hint, 'top-1 render must drop non-rendered skill from the hint text'

    assert inst._skill_hint_counts == {TOP: 1}
    assert TOP in inst._recently_skill_hinted
    assert DROPPED not in inst._recently_skill_hinted

    assert [n for call in sm.bumps for n in call] == [TOP]
    assert len(rec.hints) == 1
    _inst, _cls, n_memories, n_skills, char_count = rec.hints[0]
    assert (n_memories, n_skills) == (0, 1)
    assert char_count == len(hint)
    assert rec.hinted_names == [[TOP]]

    assert pool.inject_calls == [(INSTANCE, TOP, False)]

    if SKILL_CONVERSION_METRIC:
        conversion = mgr.summarize_skill_conversion()
        assert TOP in conversion
        assert DROPPED not in conversion
