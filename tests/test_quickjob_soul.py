"""BUG_0497 regression: empty-prompt job mints must run with the assigned
agent class's soul file, not the default orchestrator prompt.

The single mint point for root/parent-less agents is
``create_main_agent_instance``. A quick/stacked job minted with a non-default
``agent_class`` (``settings.QUICK_JOB_AGENT_CLASS``) and no explicit
``system_prompt`` previously seeded an empty system message, so
``turn_setup._refresh_system_prompt`` built the DEFAULT orchestrator prompt —
the assigned class's soul was never loaded.

These tests call the REAL ``create_main_agent_instance`` against a minimal pool
double whose ``agents_dir`` points at a tmp soul file, proving the SOUL TEXT
(not just the class string) is threaded into the seeded system message. The
soul-class-string-only check lives in test_swap_quick_continuity.py:351; this
file proves the wiring end-to-end.
"""

import threading
import types

from agent_cascade.agent_instance import AgentState
from agent_cascade.api_integration import create_main_agent_instance

MARKER = 'UNIQUE_CODER_SOUL_MARKER_0497'


def _write_soul(path, name='Coder'):
    """Write a minimally-valid soul file: '---' frontmatter fence, then a body
    carrying a distinctive marker line that must reach the system message.
    """
    path.write_text(
        '---\n'
        f'name: {name}\n'
        'tagline: test\n'
        '---\n\n'
        f'{MARKER}\n',
        encoding='utf-8',
    )


class _PoolDouble:
    """Minimal pool surface ``create_main_agent_instance`` needs to mint an instance.

    Provides only ``agents_dir`` (soul lookup), ``instance_state`` (the
    post-mint populate), and ``create_instance`` (which stores the seeded
    ``conversation`` verbatim on the returned instance). Deliberately has NO
    ``skill_manager``, so self-augmentation injection early-returns and the
    seeded system message stays deterministic.
    """

    def __init__(self, agents_dir):
        self.agents_dir = agents_dir
        self.instance_state = {}
        self.instances = {}

    def create_instance(self, *, instance_name, agent_class, parent_instance,
                        max_turns, conversation):
        inst = types.SimpleNamespace(
            instance_name=instance_name,
            agent_class=agent_class,
            parent_instance=parent_instance,
            max_turns=max_turns,
            conversation=conversation,
            state=AgentState.IDLE,
            _compression_lock=threading.RLock(),
            _state_lock=threading.RLock(),
        )
        self.instances[instance_name] = inst
        return inst


def test_empty_prompt_mint_loads_class_soul(tmp_path):
    """Empty system_message_content + a non-default agent_class -> the class's
    soul becomes the seeded system message.
    """
    _write_soul(tmp_path / 'coder_soul.md')
    pool = _PoolDouble(agents_dir=tmp_path)

    inst = create_main_agent_instance(
        pool, 'job_soul', system_message_content='', agent_class='coder',
    )

    sys_content = inst.conversation[0].content
    assert sys_content, f'expected a non-empty system message, got {sys_content!r}'
    assert MARKER in sys_content, (
        f'class soul was not loaded into the seeded system message: {sys_content!r}'
    )


def test_missing_soul_class_keeps_empty_system_message(tmp_path):
    """A class with NO soul file preserves the existing empty-prompt behavior:
    an empty system message is seeded (no crash, no default fallback text).
    """
    pool = _PoolDouble(agents_dir=tmp_path)  # no no_such_class_soul.md present

    inst = create_main_agent_instance(
        pool, 'job_nosoul', system_message_content='', agent_class='no_such_class',
    )

    assert inst.conversation[0].content == ''


def test_explicit_prompt_wins_over_soul(tmp_path):
    """A non-empty system_message_content is used verbatim; the soul is NOT loaded.
    """
    _write_soul(tmp_path / 'coder_soul.md')
    pool = _PoolDouble(agents_dir=tmp_path)
    explicit = 'EXPLICIT PROMPT TAKES PRECEDENCE'

    inst = create_main_agent_instance(
        pool, 'job_explicit', system_message_content=explicit, agent_class='coder',
    )

    content = inst.conversation[0].content
    # The explicit prompt heads the system message; the session-metadata block
    # (orthogonal to this bug) may follow it, so assert a prefix rather than
    # exact equality. Soul must NOT have been merged in.
    assert content.startswith(explicit), (
        f'explicit prompt was not used verbatim as the head: {content!r}'
    )
    assert MARKER not in content, (
        f'explicit prompt path must not load the class soul; found marker in {content!r}'
    )
