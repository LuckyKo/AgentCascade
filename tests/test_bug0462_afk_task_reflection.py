"""BUG_0462 — AFK `[TASK]` block must survive a trailing skill reflection.

The AFK Admin's direct-run dispatch (`run_child_core(..., extract_task=True)`) used to
parse only `conv[-1]`. When the run extended into an auto-skill reflection, `conv[-1]`
was reflection history, so the `[TASK]…[END]` block was replaced by the reflection and
the assigned work was silently dropped. The fix prefers the pre-reflection snapshot
(`instance._auto_skill_task_output`) whenever it is set for the current run.

Non-vacuous: `test_reflection_tail_without_snapshot_drops_task` documents the pre-fix
behaviour (the reflection is returned), so the snapshot test would fail against the
un-fixed tree.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agent_cascade import child_runner

TASK_MSG = 'Analysis complete.\n\n[TASK] Fix BUG_0460 (module-logger sweep) [END]'
REFLECTION_MSG = 'SKILL REFLECTION: I learned to sweep module loggers in one pass.'


def _run(conv, inst):
    """Drive the real run_child_core extract_task branch with a mocked engine."""
    engine = MagicMock()
    engine._create_and_run_agent.return_value = (inst, conv)
    pool = MagicMock()
    with patch.object(child_runner, '_check_status', return_value=(False, False)), \
         patch.object(child_runner, '_sum_subtree_tokens_and_cost', return_value=(0, 0.0)):
        return child_runner.run_child_core(
            engine=engine, pool=pool, agent_class='admin', instance_name='AFK_Admin',
            args={}, caller_name='Maine', child_depth=1, extract_task=True)


def _inst(snapshot=None, dirty=False):
    return SimpleNamespace(_auto_skill_task_output=snapshot, _auto_skill_dirty_stop=dirty)


def test_task_block_survives_trailing_reflection():
    """The reported bug: TASK in the pre-reflection message, reflection last.

    Pre-fix (RED): conv[-1] is the reflection, no block -> the whole reflection is
    returned and the task is dropped. Post-fix: the task snapshot yields the block.
    """
    conv = [
        {'role': 'user', 'content': 'AFK prompt'},
        {'role': 'assistant', 'content': TASK_MSG},
        {'role': 'user', 'content': 'Reflect and create a skill from this run.'},
        {'role': 'assistant', 'content': REFLECTION_MSG},
    ]
    assert _run(conv, _inst(snapshot=TASK_MSG)) == 'Fix BUG_0460 (module-logger sweep)'


def test_reflection_echoing_task_format_does_not_shadow_task():
    """A reflection that mentions the [TASK]...[END] format must not be mistaken for it.

    This is why the fix prefers the snapshot unconditionally instead of testing
    conv[-1] for a block: the literal format mention would match the block regex.
    """
    conv = [
        {'role': 'assistant', 'content': TASK_MSG},
        {'role': 'user', 'content': 'Reflect.'},
        {'role': 'assistant', 'content': 'I used the [TASK] ... [END] contract.'},
    ]
    assert _run(conv, _inst(snapshot=TASK_MSG)) == 'Fix BUG_0460 (module-logger sweep)'


def test_dirty_stop_still_extracts_snapshot_block():
    """A dirty (last-turn tool-call) trigger has no clean task answer tail, but if the
    snapshot carries a real block it is still the task — never the reflection."""
    conv = [
        {'role': 'assistant', 'content': TASK_MSG},
        {'role': 'assistant', 'content': REFLECTION_MSG},
    ]
    assert _run(conv, _inst(snapshot=TASK_MSG, dirty=True)) == \
        'Fix BUG_0460 (module-logger sweep)'


def test_dirty_stop_without_snapshot_block_keeps_previous_tail_behaviour():
    """On a dirty stop the snapshot may be a mid-run progress note; without a block it
    must not be posted as the task — keep the pre-existing conv[-1] behaviour."""
    conv = [
        {'role': 'assistant', 'content': 'Let me check the logs first.'},
        {'role': 'assistant', 'content': REFLECTION_MSG},
    ]
    assert _run(conv, _inst(snapshot='Let me check the logs first.', dirty=True)) == \
        REFLECTION_MSG


def test_reflection_tail_without_snapshot_drops_task():
    """Control: with no snapshot (the pre-fix state), the reflection displaces the task.

    This is the exact failure mode BUG_0462 reports; asserting it keeps the regression
    test non-vacuous (the snapshot tests fail if the fix is reverted).
    """
    conv = [
        {'role': 'assistant', 'content': TASK_MSG},
        {'role': 'assistant', 'content': REFLECTION_MSG},
    ]
    assert _run(conv, _inst(snapshot=None)) == REFLECTION_MSG


def test_normal_run_block_in_final_message_unchanged():
    """No reflection: conv[-1] is the block-bearing message (BUG_0406 contract)."""
    conv = [
        {'role': 'assistant', 'content': 'earlier analysis, no block'},
        {'role': 'assistant', 'content': 'Net: done\n\n[TASK] Complete BUG_0404 Phase 2 [END]'},
    ]
    assert _run(conv, _inst(snapshot=None)) == 'Complete BUG_0404 Phase 2'


def test_no_block_anywhere_falls_back_to_whole_last_message():
    """Existing safety net: no block in the snapshot nor the tail -> whole tail message."""
    conv = [{'role': 'assistant', 'content': 'Just a plain final message.'}]
    assert _run(conv, _inst(snapshot=None)) == 'Just a plain final message.'


def test_no_block_in_snapshot_falls_back_to_snapshot_text():
    """A set snapshot with no block is still the pre-reflection message; return it
    verbatim rather than the reflection tail (the Admin skipped the block contract)."""
    conv = [
        {'role': 'assistant', 'content': 'Please continue the migration.'},
        {'role': 'assistant', 'content': REFLECTION_MSG},
    ]
    assert _run(conv, _inst(snapshot='Please continue the migration.')) == \
        'Please continue the migration.'
