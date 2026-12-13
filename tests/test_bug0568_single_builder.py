"""BUG_0568 verification: single ``conv[0]`` builder byte-identity + propagation.

The refactor consolidated every system-prompt (``conversation[0]``) assembly and refresh
path onto ONE live-source builder (:func:`build_instance_system_prompt`), so creation,
soul refresh, per-turn refresh, chapter rotation and restore produce the same bytes, and a
base-portion change propagates to live instances on a soul refresh. These tests exercise the
REAL code paths (``build_instance_system_prompt``,
``AgentPool._apply_soul_refresh_to_existing_instances``,
``compression.core._refresh_rotated_sys_log_path``, the ``SessionFile`` save→restore
round-trip) rather than re-implementing the logic.

Harness notes (see .agent_lessons runner-fresh-root-builder-call-mocks-need-fallback and
soul-base-prefers-system-message-mock-render-empty):
* A REAL ``AgentPool`` over a temp soul (the ``soul_pool`` pattern from
  test_soul_refresh_existing_instances.py) backs every test — ``api_router._config_dir``
  must be a ``pathlib.Path`` or ``AgentPool.__init__`` raises, so we use pytest ``tmp_path``.
* ``pool.get_logger`` is pinned to a constant log object: the real logger mints a new
  timestamped path per call, which would make the volatile ``- Your log Path:`` line differ
  between two builds. Pinning keeps the byte-identity comparison deterministic and avoids
  writing real log files.
* ``_resolve_untrusted_wrapper_flag`` lets ``AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT`` override
  ``pool.settings`` (env wins), so an autouse fixture deletes it; tests then drive the flag
  via ``pool.settings.untrusted_tool_output_wrapper`` (a real bool) deterministically.
"""

import time
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_instance import AgentInstance
from agent_cascade.engine.system_prompt import (
    SECTION_ACTIVE_SKILLS,
    SECTION_AVAILABLE_AGENTS,
    SECTION_SESSION_METADATA,
    SECTION_TRUST_BOUNDARY,
    SESSION_METADATA_TRAILER,
    build_instance_system_prompt,
    extract_section,
    parse_work_folders,
)
from agent_cascade.llm.schema import Message, SYSTEM
from agent_cascade.session_file import SessionFile

# Minimal soul; ``AgentPool`` parses it into an Assistant without an LLM connection.
_SOUL = """---
name: SoulRefreshTest
tagline: Minimal test soul
---

You are the original soul body.
"""

# Determinism pins: ``_build_session_metadata`` stamps ``- System:`` from ``system_started_at``
# (falling back to wall-clock when unset), and the log-path line from ``pool.get_logger``.
# Pinning both keeps two builds of the SAME instance byte-deterministic.
FIXED_STARTED_AT = '2026-01-01 00:00'
FIXED_LOG_PATH = '/fixed/log.jsonl'
_SELF_AUG_BODY = ('Skill body: discover a skill, load its instructions, apply them, '
                  'and verify the result before reporting.')


@pytest.fixture(autouse=True)
def _deterministic_untrusted_flag(monkeypatch):
    """Make the trust-boundary flag deterministic regardless of the host environment.

    ``_resolve_untrusted_wrapper_flag`` gives an explicitly-set
    ``AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT`` env var precedence OVER ``pool.settings``. On a
    host that sets it the trust-boundary assertions become host-dependent; deleting it here
    keeps ``pool.settings`` authoritative.
    """
    monkeypatch.delenv('AGENT_CASCADE_UNTRUSTED_TOOL_OUTPUT', raising=False)


@pytest.fixture
def soul_pool(tmp_path):
    """A real ``AgentPool`` over a temp agents dir with one minimal ``*_soul.md``.

    Mirrors ``tests/test_soul_refresh_existing_instances.py::soul_pool`` (mocked
    OperationManager / TelemetryCollector / APIRouter). ``pool.get_logger`` is then pinned to
    a constant path so the volatile Session-Metadata log line is deterministic across builds.
    """
    agents_dir = tmp_path / 'agents'
    agents_dir.mkdir()
    soul = agents_dir / 'soulrefreshtest_soul.md'
    soul.write_text(_SOUL, encoding='utf-8')

    llm_cfg = {
        'model': 'test_model',
        'model_server': 'http://localhost:1234/v1',
        'api_key': 'EMPTY',
    }

    with patch('agent_cascade.operation_manager.OperationManager') as mock_op_mgr, \
         patch('agent_cascade.telemetry.TelemetryCollector'), \
         patch('agent_cascade.api_router.APIRouter') as mock_router:
        op_mgr = MagicMock()
        op_mgr.base_dir = MagicMock()
        op_mgr.base_dir.__str__ = lambda self: str(tmp_path / 'workspace')
        op_mgr.extra_work_folders_ro = []
        op_mgr.extra_work_folders_rw = []
        mock_op_mgr.return_value = op_mgr

        router = MagicMock()
        router.get_effective_concurrency.return_value = 1
        router.get_llm_config.return_value = llm_cfg
        router.default_llm_cfg = llm_cfg
        # AgentPool.__init__ does api_router._config_dir / filename — must be a Path.
        router._config_dir = tmp_path
        mock_router.return_value = router

        from agent_cascade.agent_pool import AgentPool
        pool = AgentPool(
            llm_cfg=llm_cfg,
            agents_dir=str(agents_dir),
            workspace_dir=str(tmp_path / 'workspace'),
        )

    # Pin the logger so the per-run log path is constant (the real logger mints a fresh
    # timestamped file per call) and no real log files are written during these tests.
    pool.get_logger = lambda *a, **k: type('PinnedLog', (), {'log_path': FIXED_LOG_PATH})()
    return pool


def _template_key(pool):
    assert pool.templates, 'template discovery produced no templates'
    return next(iter(pool.templates))


def _bare_inst(pool, name, agent_class, *, sys_body='', frozen=True,
               soul_body_hash=None, loaded_skills=None, saved_folders=None,
               bespoke=None, extra_tail=None):
    """A bare ``AgentInstance`` for the builder/refresh paths.

    ``system_started_at`` is pinned so the Session-Metadata ``- System:`` line is identical
    across two rebuilds; ``parent_instance`` is ``None`` so the volatile ``Supervisor``/own-log
    lookups are skipped for non-stable classes. ``extra_tail`` appends non-system messages so a
    caller can assert ``conv[1:]`` survives a rebuild untouched.
    """
    conversation = [Message(role=SYSTEM, content=sys_body)]
    if extra_tail:
        conversation.extend(extra_tail)
    inst = AgentInstance(
        instance_name=name,
        agent_class=agent_class,
        conversation=conversation,
        created_at=time.monotonic(),
        last_activity=time.monotonic(),
        latest_marker_index=-1,
        system_started_at=FIXED_STARTED_AT,
        parent_instance=None,
    )
    inst._system_prompt_frozen = frozen
    inst._soul_body_hash = soul_body_hash
    if loaded_skills is not None:
        inst._loaded_skill_names = list(loaded_skills)
    if saved_folders is not None:
        inst._saved_work_folders = saved_folders
    if bespoke is not None:
        inst._bespoke_base_override = bespoke
    return inst


def _skill_manager(self_aug_body=_SELF_AUG_BODY, deleted_names=()):
    """A ``skill_manager`` double: real ``str`` bodies, ``None`` for deleted names.

    ``load_full_instructions`` must accept ``count_load`` (the builder passes ``count_load=False``)
    and return ``None`` for hard-deleted skills so the caller can assert the builder skips them.
    """
    def _load(name, count_load=True, **kwargs):
        if name in deleted_names:
            return None
        if name == 'self-augmentation':
            return self_aug_body
        return f'{name} live body'
    sm = MagicMock()
    sm.load_full_instructions = MagicMock(side_effect=_load)
    return sm


# ── 1. Creation vs. refresh byte-identity ─────────────────────────────────────

@pytest.mark.parametrize(
    'case',
    ['zero_skills', 'hard_deleted_skill'],
    ids=['zero_active_skills', 'hard_deleted_skill_returns_none'],
)
def test_creation_vs_refresh_byte_identity(soul_pool, case):
    """A freshly-built ``conv[0]`` and the ``conv[0]`` after a soul refresh of the SAME
    instance in the SAME pool state are byte-identical.

    The "fresh" prompt is what the runner composes at creation
    (``build_instance_system_prompt``); the "refreshed" prompt is what
    ``_apply_soul_refresh_to_existing_instances`` writes when the instance's marker is stale.
    Both drive the single builder over one pool, so the only thing that could differ is the
    build path — which the assertion proves does not.

    Folded parameter cases (per the verification plan):
    * ``zero_skills`` — no active skills; an empty ``## Active Skills`` behaves identically.
    * ``hard_deleted_skill`` — a loaded skill whose ``load_full_instructions`` returns ``None``
      is skipped (no ``None`` emitted, no crash) and still byte-identical.
    """
    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.untrusted_tool_output_wrapper = True  # exercise trust in identity too

    if case == 'zero_skills':
        loaded = []
        deleted = ()
    else:
        loaded = ['self-augmentation', 'doomed-skill']
        deleted = ('doomed-skill',)
    pool.skill_manager = _skill_manager(deleted_names=deleted)

    inst = _bare_inst(pool, 'ByteId1', key, sys_body='', loaded_skills=loaded)
    pool.instances['ByteId1'] = inst

    # Creation-time compose (runner path): builder resolves skills live from _loaded_skill_names.
    fresh = build_instance_system_prompt(pool, inst)
    assert fresh, 'builder returned an empty prompt'
    inst.conversation[0].content = fresh
    inst._system_prompt_frozen = False

    pool._apply_soul_refresh_to_existing_instances()  # marker None -> stale -> rebuild
    refreshed = inst.conversation[0].content

    assert fresh == refreshed, (
        'creation and refresh must produce byte-identical conv[0]:\n'
        f'--- fresh ---\n{fresh}\n--- refreshed ---\n{refreshed}')
    # Base identity + trust boundary land on both paths.
    assert refreshed.startswith(f'You are {inst.instance_name}.')
    assert refreshed.count(SECTION_TRUST_BOUNDARY) == 1

    if case == 'zero_skills':
        assert extract_section(refreshed, SECTION_ACTIVE_SKILLS) is None
    else:
        skills = extract_section(refreshed, SECTION_ACTIVE_SKILLS)
        assert skills is not None
        assert '### Skill self-augmentation' in skills
        # A hard-deleted skill (load returns None) is skipped, not emitted as None.
        assert '### Skill doomed-skill' not in refreshed
        assert 'None' not in skills
        # None-inflation guard: internal rebuilds fetch with count_load=False so a rebuild
        # never bumps the bandit counters. assert_called_with only checks the LAST call, so
        # inspect the whole call list (the deleted skill is fetched last and returns None).
        calls = pool.skill_manager.load_full_instructions.call_args_list
        fetched = [c.args[0] for c in calls]
        assert 'self-augmentation' in fetched and 'doomed-skill' in fetched
        for c in calls:
            assert c.kwargs.get('count_load') is False, f'internal rebuild must use count_load=False: {c}'


# ── 2. Base-portion propagation ───────────────────────────────────────────────

def test_base_portion_propagation(soul_pool):
    """Changing the base-portion (``template.system_message``, the canonical base that
    ``soul_base_content`` and ``_compute_template_hash`` share) propagates to an existing
    instance's ``conv[0]`` on a soul refresh.

    The instance carries the OLD hash so it is stale, then the notice is rewritten — the
    refresh must rewrite ``conv[0]`` with the NEW notice (not a false no-op).
    """
    pool = soul_pool
    key = _template_key(pool)
    base_v1 = ('You are SoulRefreshTest.\nMinimal test soul\n\nBody.\n'
               'User Approval System:\n- notice-v1')
    pool.templates[key].system_message = base_v1
    old_hash = pool._compute_template_hash(key)
    assert old_hash is not None

    inst = _bare_inst(pool, 'Prop1', key, sys_body='', soul_body_hash=old_hash)
    pool.instances['Prop1'] = inst

    # Rewrite the base-portion notice (e.g. an edited user_approval_system_notice).
    pool.templates[key].system_message = (
        'You are SoulRefreshTest.\nMinimal test soul\n\nBody.\n'
        'User Approval System:\n- notice-v2-UPDATED')
    assert pool._compute_template_hash(key) != old_hash  # base change busts the hash

    pool._apply_soul_refresh_to_existing_instances()

    content = inst.conversation[0].content
    assert '- notice-v2-UPDATED' in content, 'base-portion change must propagate to conv[0]'
    assert 'notice-v1' not in content, 'stale base-portion must be gone'
    assert inst._system_prompt_frozen is False


# ── 3. Live-source section rebuild ────────────────────────────────────────────

def test_live_source_section_rebuild(soul_pool):
    """A soul refresh re-derives skill bodies, the agent registry and the trust-boundary
    state from LIVE sources while preserving ``_saved_work_folders`` and ``conv[1:]``.

    Steps: build an initial prompt with OLD skill body / single-template registry / trust OFF;
    then flip all three live sources (NEW body, second template registered, trust ON) and
    refresh. The rebuilt prompt reflects every live change. The session's saved folders are
    re-stashed from the OLD prompt and survive, and the user tail (``conv[1:]``) is untouched.
    """
    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.untrusted_tool_output_wrapper = False  # trust OFF in the initial build

    saved = {'ro': ['C:/ref/a', 'C:/ref/b'], 'rw': ['N:/work/x', 'N:/work/y']}
    user_tail = [Message(role='user', content='keep me untouched'),
                 Message(role='assistant', content='tail response')]

    # OLD skill body, registry without the extra agent, trust off.
    pool.skill_manager = _skill_manager(self_aug_body='OLD live body')
    inst = _bare_inst(pool, 'Live1', key, sys_body='',
                      loaded_skills=['self-augmentation'], saved_folders=saved,
                      extra_tail=user_tail)
    pool.instances['Live1'] = inst
    initial = build_instance_system_prompt(pool, inst)
    inst.conversation[0].content = initial
    inst._soul_body_hash = 'STALE_OLD_HASH'

    assert 'OLD live body' in extract_section(initial, SECTION_ACTIVE_SKILLS)
    assert SECTION_TRUST_BOUNDARY not in initial
    assert 'extratest' not in initial  # extra agent not registered yet

    # Flip every live source.
    pool.skill_manager = _skill_manager(self_aug_body='NEW live body')
    extra = MagicMock()
    extra.system_message = 'You are extratest.\nExtra soul.'
    extra.description = 'Extra helper soul'
    extra.agent_class = 'extratest'
    extra.function_map = {'call_agent': MagicMock()}
    pool.templates['extratest'] = extra
    pool.settings.untrusted_tool_output_wrapper = True

    pool._apply_soul_refresh_to_existing_instances()
    content = inst.conversation[0].content

    # Live skill body update.
    skills = extract_section(content, SECTION_ACTIVE_SKILLS)
    assert 'NEW live body' in skills and 'OLD live body' not in skills
    # Live registry change: the new agent now appears in AVAILABLE AGENTS (real format is
    # ``- **name**: tagline`` — see the AVAILABLE AGENTS rendering in helpers).
    avail = extract_section(content, SECTION_AVAILABLE_AGENTS)
    assert avail is not None
    assert '- **extratest**: Extra helper soul' in avail, avail
    # Live trust-boundary state flips ON.
    assert content.count(SECTION_TRUST_BOUNDARY) == 1
    # _saved_work_folders survive and re-render the session's paths (not the live OM).
    assert inst._saved_work_folders == saved
    metadata = extract_section(content, SECTION_SESSION_METADATA)
    assert parse_work_folders(metadata) == {'ro': sorted(saved['ro']), 'rw': sorted(saved['rw'])}
    # conv[1:] untouched.
    assert [m.content for m in inst.conversation[1:]] == [
        'keep me untouched', 'tail response']


# ── 4. Compression alignment ──────────────────────────────────────────────────

def test_chapter_rotation_matches_builder(soul_pool):
    """``_refresh_rotated_sys_log_path`` rewrites the working-set system message to exactly
    what ``build_instance_system_prompt`` produces (so the on-disk head SYS matches the live
    prompt), and is a no-op when content already equals it. A stable class early-returns.
    """
    from agent_cascade.compression.core import _refresh_rotated_sys_log_path

    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.untrusted_tool_output_wrapper = True
    pool.skill_manager = _skill_manager()

    inst = _bare_inst(pool, 'Rot1', key, sys_body='STALE', loaded_skills=['self-augmentation'])
    pool.instances['Rot1'] = inst
    # The working set's SYS message is the SAME object the instance holds (a chapter rotate
    # operates on the live working set), so the rewrite lands on conv[0] too.
    working_set = [inst.conversation[0]]
    log_inst = MagicMock()

    expected = build_instance_system_prompt(pool, inst)
    assert expected  # builder produced a real prompt to compare against
    inst._last_config_version = 5  # non-sentinel value to prove the reset

    changed = _refresh_rotated_sys_log_path(pool, inst, log_inst, working_set)
    assert changed is True, 'rotation must rewrite a stale SYS message'
    assert working_set[0].content == expected, 'rotated conv[0] must equal the single-builder output'
    assert inst.conversation[0].content == expected  # same object -> instance reflects it
    assert inst._last_config_version == -1, 'rotation must force a next-turn spine re-slice'

    # No-op when the head already carries the builder output.
    changed_again = _refresh_rotated_sys_log_path(pool, inst, log_inst, working_set)
    assert changed_again is False, 'a byte-identical SYS must not be rewritten'
    log_inst.rewrite_log_with_history.assert_called_once()  # only the first rewrite touched the log

    # Stable class early-return: a stable instance is never rebuilt by rotation.
    stable = _bare_inst(pool, 'RotStable', 'security', sys_body='STABLE STALE')
    stable_conv = [stable.conversation[0]]
    changed_stable = _refresh_rotated_sys_log_path(pool, stable, MagicMock(), stable_conv)
    assert changed_stable is False
    assert stable.conversation[0].content == 'STABLE STALE'


# ── 5. Bespoke-base survival + save→restore→refresh round-trip ─────────────────

_BESPOKE = 'BESPOKE JOB BASE\n\nCustom bespoke instructions that must survive.'


def test_bespoke_base_survives_refresh(soul_pool):
    """A bespoke base stashed on ``_bespoke_base_override`` survives a soul refresh —
    ``conv[0]`` keeps the caller-authored base instead of re-deriving from
    ``template.system_message``.
    """
    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    inst = _bare_inst(pool, 'Bespoke1', key, sys_body='', soul_body_hash=None,
                      bespoke=_BESPOKE)
    pool.instances['Bespoke1'] = inst

    pool._apply_soul_refresh_to_existing_instances()
    content = inst.conversation[0].content

    assert 'Custom bespoke instructions that must survive.' in content
    assert 'the original soul body' not in content, 'bespoke base must not be re-derived from template'


def test_bespoke_base_save_restore_refresh_round_trip(soul_pool):
    """The step-8 persistence path, exercised end-to-end: set the stash -> save the session
    (assert ``SessionFile.bespoke_base_override`` is serialized) -> restore (assert the field
    is re-stashed on the recreated root) -> refresh -> assert ``conv[0]`` keeps the bespoke base.

    A loaded session IS recreated as a root, so without persistence the post-restore refresh
    would re-derive from the template and clobber the bespoke base.
    """
    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    inst = _bare_inst(pool, 'Roundtrip1', key, sys_body='', bespoke=_BESPOKE)
    assert inst._bespoke_base_override == _BESPOKE

    # ── SAVE: map the live instance onto the line-1 metadata the logger persists, then
    # build the SessionFile the manifest writer would emit, and confirm the field serializes.
    line1_metadata = {
        'instance_name': inst.instance_name,
        'agent_class': key,
        'bespoke_base_override': getattr(inst, '_bespoke_base_override', None),
    }
    sf = SessionFile.from_metadata(
        session_id='rt1', metadata=line1_metadata, active_log_path='rt1.jsonl')
    assert sf.bespoke_base_override == _BESPOKE
    assert sf.to_dict()['bespoke_base_override'] == _BESPOKE, 'must be serialized on disk'
    # On-disk dict round-trips through the tolerant from_dict registry without loss.
    rt = SessionFile.from_dict(sf.to_dict())
    assert rt.bespoke_base_override == _BESPOKE

    # ── RESTORE: drive the real re-stash in _create_and_hydrate_restored_instance, which
    # recreates the session AS A ROOT, feeding the round-tripped manifest metadata.
    msg_objects = [Message(role=SYSTEM, content='restored conv0'),
                   Message(role='user', content='restored turn')]
    cleaned = [{'role': SYSTEM, 'content': 'restored conv0'},
               {'role': 'user', 'content': 'restored turn'}]
    restored = pool._create_and_hydrate_restored_instance(
        instance_name='Roundtrip1', agent_class=key, msg_objects=msg_objects,
        restore_display_name=None, cleaned=cleaned, metadata=rt.to_dict())
    assert restored is pool.instances['Roundtrip1']
    assert restored._bespoke_base_override == _BESPOKE, 'bespoke base must be re-stashed on restore'

    # ── REFRESH after restore: conv[0] keeps the bespoke base (not re-derived from template).
    restored._system_prompt_frozen = False
    restored._soul_body_hash = None
    pool._apply_soul_refresh_to_existing_instances()
    content = restored.conversation[0].content
    assert 'Custom bespoke instructions that must survive.' in content
    assert 'the original soul body' not in content, 'a post-restore refresh must not clobber bespoke base'


# ── 6. No regressions ─────────────────────────────────────────────────────────

def test_recall_system_prompt_is_byte_identical(soul_pool):
    """The recall fast-path (``_is_recall``) keeps ``conv[0]`` byte-for-byte.

    Drives the REAL trigger: ``_prepare_child_system_message`` with ``is_reuse=True``,
    ``session_was_loaded=False`` and a system-message head — the exact condition that computes
    ``_is_recall``. After the builder produces ``conv[0]``, the pool's live sources are
    deliberately FLIPPED (new skill body, trust boundary on) so any rebuild would change the
    prompt; the recall branch must return the existing message verbatim and never fetch skills.
    """
    import types
    from agent_cascade.engine import system_agent as _sa
    owner = next(c for c in vars(_sa).values()
                 if isinstance(c, type) and '_prepare_child_system_message' in vars(c))
    prepare = owner._prepare_child_system_message

    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.untrusted_tool_output_wrapper = False
    pool.skill_manager = _skill_manager(self_aug_body='INITIAL body')

    inst = _bare_inst(pool, 'Recall1', key, sys_body='', loaded_skills=['self-augmentation'])
    pool.instances['Recall1'] = inst
    built = build_instance_system_prompt(pool, inst)
    inst.conversation[0].content = built

    # Flip live sources: a rebuild would now produce different bytes. Recall must not rebuild.
    pool.skill_manager = _skill_manager(self_aug_body='MUTATED body that must NOT appear')
    pool.settings.untrusted_tool_output_wrapper = True

    stub = types.SimpleNamespace(pool=pool)
    sys_msg, _args = prepare(
        stub, inst, 'Recall1', args={'load_skill': 'some-other-skill'},
        is_reuse=True, session_was_loaded=False,
        advisor_recommended_skills=None, advisor_task_notes='')

    assert sys_msg is inst.conversation[0], 'recall must return the existing message, not a new one'
    assert inst.conversation[0].content == built, 'recall must keep conv[0] byte-for-byte'
    assert 'MUTATED body' not in inst.conversation[0].content
    pool.skill_manager.load_full_instructions.assert_not_called()


def test_session_restore_keeps_system_prompt_frozen(soul_pool):
    """``_self_heal_restored_metadata`` freezes the restored ``conv[0]`` so a restart keeps
    its KV-cache prefix (``BUG_0566``): after the self-heal, ``_system_prompt_frozen`` is True.
    """
    pool = soul_pool
    key = _template_key(pool)
    inst = _bare_inst(pool, 'Restored1', key, sys_body='restored conv0',
                      frozen=False, soul_body_hash=None)
    pool.instances['Restored1'] = inst
    cleaned = [{'role': SYSTEM, 'content': 'restored conv0'}]

    pool._self_heal_restored_metadata(inst, cleaned, 'Restored1')

    assert inst._system_prompt_frozen is True
    # The self-heal re-injects Session Metadata (does not wipe the restored body).
    assert 'restored conv0' in inst.conversation[0].content
    assert extract_section(inst.conversation[0].content, SECTION_SESSION_METADATA) is not None


@pytest.mark.parametrize('stable_cls', ['security', 'compressor'])
def test_stable_full_builder_output_byte_identity_and_no_skills(soul_pool, stable_cls):
    """Extend the L1 prefix-stability guarantee to the FULL builder output (not just
    base+metadata): for stable oversight classes the single builder's complete ``conv[0]``
    (base + metadata + resources + trust) is byte-identical across two callers, and
    ``self-augmentation`` is hard-filtered so NO ``## Active Skills`` block is emitted.

    Built on the real temp pool (not a ``MagicMock``): a ``MagicMock`` pool defeats
    ``_get_active_functions_from_template``/disabled-tools resolution (truthy auto-attrs) and
    yields no ``## AVAILABLE AGENTS`` section, so the full output could not be exercised. The
    stable-class template is a shallow clone of the discovered soul (real, non-MagicMock
    ``function_map``) with identity/class rewritten.
    """
    import copy
    from agent_cascade.shared_init import STABLE_SYSTEM_PROMPT_CLASSES
    assert stable_cls in STABLE_SYSTEM_PROMPT_CLASSES

    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.settings.untrusted_tool_output_wrapper = True
    # A skill manager that WOULD serve bodies — the stable hard-filter must ignore it.
    pool.skill_manager = _skill_manager()

    base_tpl = pool.templates[key]
    stable_tpl = copy.copy(base_tpl)  # keep the real function_map so resources render
    stable_tpl.agent_class = stable_cls
    stable_tpl.system_message = (f'You are {stable_cls}.\n\n'
                                 f'# Role\nDeterministic {stable_cls} soul base.\n')
    if hasattr(stable_tpl, 'base_system_message'):
        stable_tpl.base_system_message = stable_tpl.system_message

    def _render(supervisor):
        inst = AgentInstance(
            instance_name='stable_reuse_1', agent_class=stable_cls,
            conversation=[Message(role=SYSTEM, content='')],
            created_at=time.monotonic(), last_activity=time.monotonic(),
            latest_marker_index=-1, system_started_at=FIXED_STARTED_AT,
            parent_instance=supervisor,
        )
        # Seed skills to prove the hard-filter drops them for a stable class.
        inst._loaded_skill_names = ['self-augmentation', 'some-skill']
        return build_instance_system_prompt(pool, inst, template=stable_tpl)

    caller_a = _render('OrchestratorA')
    caller_b = _render('Maine')
    assert caller_a == caller_b, (
        'stable-class FULL builder conv[0] must be byte-identical across callers:\n'
        f'--- caller A ---\n{caller_a}\n--- caller B ---\n{caller_b}')
    # Full-builder coverage: base + metadata + resources + trust all present and identical;
    # skills hard-filtered (a stable class must never receive them).
    assert caller_a.startswith(f'You are stable_reuse_1.'), caller_a[:120]
    assert SECTION_SESSION_METADATA in caller_a, caller_a[:120]
    assert SECTION_AVAILABLE_AGENTS in caller_a, caller_a[:120]
    assert SECTION_TRUST_BOUNDARY in caller_a, caller_a[:120]
    assert extract_section(caller_a, SECTION_ACTIVE_SKILLS) is None, (
        'a stable class must never receive skills (self-augmentation hard-filtered)')
    # Hard-filter happens before resolve: the skill manager is never consulted at all.
    pool.skill_manager.load_full_instructions.assert_not_called()


def test_recall_skill_preservation_not_regressed(soul_pool):
    """The builder's live skill re-fetch must not inflate the load counters used for skill
    hinting — internal conv[0] rebuilds always pass ``count_load=False``.

    This guards the ``count_load`` invariant on the real ``_resolve_instance_skill_bodies``
    path for an instance with an explicit ``_loaded_skill_names``.
    """
    pool = soul_pool
    key = _template_key(pool)
    pool.settings.default_load_skill_mode = 'AUTO'
    pool.skill_manager = _skill_manager()
    inst = _bare_inst(pool, 'CountGuard1', key, sys_body='',
                      loaded_skills=['self-augmentation', 'httpx'])
    pool.instances['CountGuard1'] = inst

    build_instance_system_prompt(pool, inst)
    calls = pool.skill_manager.load_full_instructions.call_args_list
    assert calls, 'builder should have re-fetched skill bodies'
    for c in calls:
        assert c.kwargs.get('count_load') is False, f'internal rebuild must pass count_load=False: {c}'
