"""Direct unit test: create_main_agent_instance with an EMPTY system prompt.

The builtin ``/quick`` job (and any default-orchestrator job) hands
``create_main_agent_instance`` an empty ``system_message_content`` so the engine
builds the default orchestrator prompt. The empty-prompt branch used to leave the
conversation as ``[]`` — which made ``_inject_self_augmentation_skill`` bail at
``helpers._inject_skills_to_system_message`` (it early-returns on an empty
``instance.conversation``), so such jobs got tools but NOT the ``## Active Skills``
block, contradicting "runs as a full orchestrator" (BUG_0377 follow-up).

The fix seeds a single EMPTY system message instead of an empty list, giving the
skill/metadata writers a conv[0] to operate on. These tests drive the REAL
constructor against a mock pool whose ``skill_manager`` returns a deterministic
skill body, so they FAIL without the fix:
  * pre-fix, ``conversation`` is empty -> len == 0 and no skills block;
  * post-fix, there is exactly one SYSTEM message carrying the self-augmentation
    skill block.

The e2e file ``tests/test_job_e2e_nested.py`` mocks the minting factory, so it can
never exercise this branch — this file is the only direct coverage of it.

Run serially (mirrors the snapshot/job suites):
    python -m pytest tests/test_quick_job_skill_injection.py -q -o addopts=""
"""
import os
import sys
from unittest.mock import MagicMock

# Ensure the project root is importable regardless of how pytest is invoked.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent_cascade.agent_instance import AgentInstance  # noqa: E402
from agent_cascade.llm.schema import SYSTEM  # noqa: E402


# A deterministic, recognizable skill body so the assertion isn't MagicMock-repr noise.
_SELF_AUG_BODY = 'SELF-AUG-TEST-BODY: discover and load skills at runtime.'


class _CapturingLogger:
    """Minimal logger stand-in for the surface create_main_agent_instance uses."""

    def __init__(self):
        self.data = {'history': [], 'metadata': {}}
        self.log_path = '/tmp/quick_job_skill_test.jsonl'

    def load_history_from_file(self):
        # No-op: a fresh session with no on-disk history, so the initial-message
        # logging branch runs.
        pass

    def log_message(self, message):  # noqa: ARG002 — captured indirectly, not asserted here
        pass


def _make_pool():
    """A mock pool sufficient to drive the REAL create_main_agent_instance.

    Unlike a bare ``MagicMock`` pool (whose ``skill_manager`` auto-attribute would
    make the skill name trivially present), ``load_full_instructions`` returns a
    real string so the injected block is deterministic and the skill name comes from
    the genuine injection path, not a repr.
    """
    pool = MagicMock()
    pool.instances = {}
    pool.instance_state = {}

    # Real operation_manager values so the metadata writer (also on this path) is
    # deterministic and doesn't raise on MagicMock reprs.
    om = MagicMock()
    om.base_dir = '/tmp/quick_job_ws'
    om.extra_work_folders_ro = []
    om.extra_work_folders_rw = []
    pool.operation_manager = om

    pool._resolve_instance_name.side_effect = lambda name, exclude=None: name

    def create_instance(instance_name, agent_class, parent_instance, max_turns, conversation):
        inst = AgentInstance(
            instance_name=instance_name,
            agent_class=agent_class,
            conversation=list(conversation),
            max_turns=max_turns,
            parent_instance=parent_instance,
            created_at=0.0,
            last_activity=0.0,
            compression_summary=None,
            latest_marker_index=-1,
        )
        pool.instances[instance_name] = inst
        return inst

    pool.create_instance.side_effect = create_instance
    pool.get_logger.return_value = _CapturingLogger()

    # Keep the test focused: no tail-sync diagnostic side effects.
    pool.settings.tail_sync_check_enabled = False
    # Explicit (not auto-MagicMock) so the skills-enabled gate is unambiguous:
    # AUTO is an enabled mode, so self-augmentation must be injected.
    pool.settings.default_load_skill_mode = 'AUTO'

    # Real, deterministic skill body returned by the injection path.
    pool.skill_manager.load_full_instructions.return_value = _SELF_AUG_BODY

    # Always-load list drives the expanded injector (self-augmentation is now a member).
    # Must be explicit: a bare MagicMock's auto-attribute iterates empty and would skip it.
    pool.get_ui_auto_load_skills_for_agent.return_value = ['self-augmentation']

    return pool


def test_empty_prompt_seeds_single_system_message_with_skill():
    """Empty system prompt -> exactly one SYSTEM conv[0] that received self-augmentation.

    This is the empty-prompt branch of create_main_agent_instance. It asserts the
    observable consequence of the fix: the system message exists (len == 1) AND the
    self-augmentation skill block was actually injected into it. Both fail without
    the fix, which left the conversation empty and skipped injection.
    """
    from agent_cascade.api_integration_pkg.runner import create_main_agent_instance

    pool = _make_pool()
    instance = create_main_agent_instance(
        pool=pool,
        instance_name='test_job',
        system_message_content='',  # the /quick default-orchestrator path
    )

    # Exactly one message, and it is a SYSTEM message — the "minimal system message"
    # the fix seeds instead of an empty list.
    assert len(instance.conversation) == 1, (
        'empty-prompt path must seed exactly one system message, got '
        f'{len(instance.conversation)}')
    assert instance.conversation[0].role == SYSTEM, (
        'the single seeded message must be a SYSTEM message')

    # The self-augmentation skill WAS injected (not silently skipped).
    content = instance.conversation[0].content
    assert '## Active Skills' in content, (
        'self-augmentation skill block missing from the empty-prompt system message')
    assert '### Skill self-augmentation' in content, (
        'the self-augmentation skill itself was not injected')
    # And the body reached the prompt verbatim, proving a real injection (not a repr).
    assert _SELF_AUG_BODY in content, (
        'injected skill body not found — injection path likely did not run')


def test_empty_prompt_injection_is_idempotent():
    """Calling the builder twice for the same instance must not duplicate the block.

    Guards against the empty-content SYSTEM message bypassing the '## Active Skills'
    idempotency guard in _inject_skills_to_system_message (the guard relies on the
    heading being detectable after the first injection, even when the original
    content was empty).
    """
    from agent_cascade.api_integration_pkg.runner import create_main_agent_instance
    from agent_cascade.execution_engine import _inject_self_augmentation_skill

    pool = _make_pool()
    instance = create_main_agent_instance(
        pool=pool, instance_name='test_job2', system_message_content='')

    # Re-run injection directly: must NOT create a second '## Active Skills' heading.
    _inject_self_augmentation_skill(pool, instance)
    content = instance.conversation[0].content
    assert content.count('## Active Skills') == 1, (
        're-injection must be idempotent; found multiple Active Skills headings')
    assert content.count('### Skill self-augmentation') == 1, (
        're-injection must not duplicate the self-augmentation skill section')
