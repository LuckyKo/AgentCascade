"""BUG_0589: a restored session's Session Metadata must show the LIVE running version.

Root cause (see .agent_lessons/bug0589-frozen-conv0-version-not-rehealed-on-restore.md):
the AC version literal is baked into conv[0]'s `- System: AgentCascade v<X> — <ts>` line at
prompt-build time; on restore both restore writers inject the block only-if-absent (a no-op on
an already-restored block), so a pre-upgrade version survives and is then frozen.

The fix makes the displayed version a LIVE attribute (read at call time via
``agent_cascade.get_version()``) and re-stamps only the version token of a restored conv[0]
(``engine.helpers.refresh_system_version_line``) from the else-branch of both restore writers.

These tests prove a version change is reflected in telemetry WITHOUT a real upgrade: the
surfaces must read ``agent_cascade.__version__`` dynamically, NOT a frozen import-time alias.
"""

import threading
from unittest.mock import MagicMock

import agent_cascade
from agent_cascade.agent_instance import AgentInstance
from agent_cascade.engine.helpers import (
    _build_session_metadata,
    refresh_system_version_line,
)
from agent_cascade.lifecycle_manager import _inject_metadata_into_message
from agent_cascade.llm.schema import SYSTEM, Message
from agent_cascade.state_ops import kv_save_label


def _restored_conv0(version: str, ts: str = '2020-01-01 00:00') -> str:
    """A restored-style conv[0] body: identity + a full Session Metadata block.

    The per-session ``ts`` is deliberately unlike anything a fresh build would emit, so a test
    can tell a version-only re-stamp (ts preserved) from a full metadata rebuild (ts re-derived).
    """
    return (
        'You are bug0589_inst.\n\n'
        '## Session Metadata\n'
        '- Supervisor: MainDev\n'
        f"- System: AgentCascade v{version} — {ts}\n"
        '- Working Dir: N:\\work\\WD\\AgentWorkspace\n'
        '- Extra Paths (Read-Only): N:\\work\\WD\n'
    )


class _HealInstance:
    """Minimal stand-in for the attributes the restore-heal path reads.

    ``_inject_metadata_into_message`` (else branch) needs only ``_compression_lock`` and
    ``_system_prompt_frozen``; ``kv_save_label`` needs ``instance_name``/``kv_birth_ts``;
    the timestamp-preservation check needs ``system_started_at``.
    """

    def __init__(self, *, name='bug0589_inst', kv_birth='20201117_095800',
                 started_at='2020-01-01 00:00', frozen=False):
        self._compression_lock = threading.RLock()
        self._system_prompt_frozen = frozen
        self.instance_name = name
        self.kv_birth_ts = kv_birth
        self.system_started_at = started_at
        # Needed only by the _build_session_metadata single-source test (root, non-stable).
        self.agent_class = 'coder'
        self.parent_instance = None
        self._saved_work_folders = None


# ────────────────────────────────────────────────────────────────────────────────
# T1 — the restore heal re-stamps a stale version to the live one, preserving the
#      per-session timestamp (proves the else/re-stamp branch, not a full rebuild).
# ────────────────────────────────────────────────────────────────────────────────
def test_restore_heal_restamps_stale_version_to_live(monkeypatch):
    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')

    # conv[0] carries v0.0.1 and a ts ("2020-01-01 00:00") that differs from the instance's
    # system_started_at, so a full rebuild would move the ts — it must NOT here.
    sys_msg = Message(role=SYSTEM, content=_restored_conv0('0.0.1'))
    inst = _HealInstance(started_at='2026-12-31 23:59')

    _inject_metadata_into_message(sys_msg, pool=None, instance=inst)

    # Version re-stamped to the live value ...
    assert '- System: AgentCascade v9.9.9 — 2020-01-01 00:00' in sys_msg.content
    # ... timestamp (session-start fact) preserved, NOT re-derived from the instance.
    assert '2026-12-31 23:59' not in sys_msg.content


def test_restore_heal_is_skipped_when_frozen():
    """A frozen prompt is left untouched (heal only runs on the unfrozen restore path)."""
    sys_msg = Message(role=SYSTEM, content=_restored_conv0('0.0.1'))
    inst = _HealInstance(frozen=True)

    _inject_metadata_into_message(sys_msg, pool=None, instance=inst)

    assert '- System: AgentCascade v0.0.1 — 2020-01-01 00:00' in sys_msg.content


# ────────────────────────────────────────────────────────────────────────────────
# T2 — the refresher is idempotent / KV-safe / safe on missing or non-string input.
# ────────────────────────────────────────────────────────────────────────────────
def test_refresh_is_idempotent_and_preserves_timestamp(monkeypatch):
    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')
    once = refresh_system_version_line(_restored_conv0('0.0.1'))
    twice = refresh_system_version_line(once)
    assert once == twice  # second call is a byte-identical no-op (no spurious [CACHE_REBUILD])


def test_refresh_noop_when_version_already_live(monkeypatch):
    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')
    content = _restored_conv0('9.9.9')
    assert refresh_system_version_line(content) == content


def test_refresh_absent_and_nonstring_are_noop(monkeypatch):
    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')
    # No version line present -> unchanged.
    absent = '## Session Metadata\n- Supervisor: User\n'
    assert refresh_system_version_line(absent) == absent
    # Non-string / empty -> returned unchanged (defensive).
    assert refresh_system_version_line(None) is None
    assert refresh_system_version_line('') == ''


# ────────────────────────────────────────────────────────────────────────────────
# T3 — the production SystemInfo tool surface reflects the LIVE (patched) version.
#      This is the load-bearing guard: it proves the telemetry the user sees reads the
#      value dynamically, not a frozen import-time alias or a fixture-injected string.
# ────────────────────────────────────────────────────────────────────────────────
def test_system_info_tool_surface_reflects_live_version(monkeypatch):
    from agent_cascade.tools.custom.system_info import SystemInfo

    class _FakePool:
        server_info = None
        instance_conversations = {}
        operation_manager = None

        def get_instance(self, name):
            return None

        def get_conversation(self, name):
            return []

    live_version = '9.9.9'
    monkeypatch.setattr(agent_cascade, '__version__', live_version)
    # Sanity: the real shipped version is not "9.9.9", so its appearance proves a live read.
    assert agent_cascade.__version__ == live_version

    tool = SystemInfo(agent_pool=_FakePool(), agent_name='orchestrator')
    out = tool.call('')

    assert f"AgentCascade Version: {live_version}" in out


# ────────────────────────────────────────────────────────────────────────────────
# T4 — the heal never re-keys session identity: kv_save_label and the per-session
#      timestamp are unchanged (version is a display attribute, never an identity key).
# ────────────────────────────────────────────────────────────────────────────────
def test_heal_does_not_rekey_session_identity(monkeypatch):
    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')
    inst = _HealInstance(name='bug0589_inst', kv_birth='20201117_095800',
                         started_at='2020-01-01 00:00')
    label_before = kv_save_label(inst)
    ts_before = inst.system_started_at

    sys_msg = Message(role=SYSTEM, content=_restored_conv0('0.0.1'))
    _inject_metadata_into_message(sys_msg, pool=None, instance=inst)

    # Identity untouched; version re-stamped.
    assert kv_save_label(inst) == label_before
    assert inst.system_started_at == ts_before
    assert '- System: AgentCascade v9.9.9' in sys_msg.content


# ────────────────────────────────────────────────────────────────────────────────
# Single-source guard — _build_session_metadata renders the live version too, so the
# FRESH path and the RESTORED heal agree (no second render of the version string).
# ────────────────────────────────────────────────────────────────────────────────
def test_build_session_metadata_uses_live_version(monkeypatch):
    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')
    inst = _HealInstance()
    block = _build_session_metadata(pool=None, instance=inst)
    assert '- System: AgentCascade v9.9.9' in block


# ────────────────────────────────────────────────────────────────────────────────
# T1b — restore writer B: create_main_agent_instance (api_integration_pkg.runner).
#       The session_io path uses writer A (_inject_metadata_into_message); the main/root
#       agent restored through create_main_agent_instance uses a SEPARATE else-heal branch.
#       Driven for real (real AgentInstance via a mock pool), mirroring
#       tests/test_root_agent_metadata_persist.py so it is hermetic (no model/network).
# ────────────────────────────────────────────────────────────────────────────────
class _CapturingLogger:
    """Minimal logger stand-in mirroring the surface create_main_agent_instance uses."""

    def __init__(self):
        self.data = {'history': [], 'metadata': {}}
        self.log_path = '/tmp/bug0589b.jsonl'
        self.logged_messages = []

    def load_history_from_file(self):
        # Models a fresh session with no existing disk history, so the initial-message
        # logging branch runs (the healed conv[0] must reach the log).
        pass

    def log_message(self, message):
        self.logged_messages.append(message)


def _make_restore_pool():
    """Mock pool sufficient to drive create_main_agent_instance + the real heal branch.

    operation_manager carries real strings (not MagicMock reprs) so metadata is
    deterministic. Mirrors test_root_agent_metadata_persist._make_pool.
    """
    pool = MagicMock()
    pool.instances = {}
    pool.instance_state = {}

    om = MagicMock()
    om.base_dir = '/tmp/bug0589b_ws'
    om.extra_work_folders_ro = []
    om.extra_work_folders_rw = []
    pool.operation_manager = om

    pool._resolve_instance_name.side_effect = lambda name, exclude=None: name

    def create_instance(instance_name, agent_class, parent_instance, max_turns, conversation):
        inst = AgentInstance(
            instance_name=instance_name,
            agent_class=agent_class,
            conversation=list(conversation),  # shallow: Message objects stay shared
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

    cap = _CapturingLogger()
    pool.get_logger.return_value = cap
    pool._captured_logger = cap
    pool.settings.tail_sync_check_enabled = False
    return pool


def _logged_system_contents(pool):
    out = []
    for m in pool._captured_logger.logged_messages:
        role = m.get('role') if isinstance(m, dict) else getattr(m, 'role', None)
        if role in (SYSTEM, 'system'):
            out.append(m.get('content', '') if isinstance(m, dict) else getattr(m, 'content', ''))
    return out


def test_runner_writer_b_heal_restamps_stale_version(monkeypatch):
    """Writer B's else-heal re-stamps a restored conv[0]'s stale version to the live value,
    preserving the per-session timestamp (re-stamp, not rebuild), and it reaches the log."""
    from agent_cascade.api_integration_pkg.runner import create_main_agent_instance

    monkeypatch.setattr(agent_cascade, '__version__', '9.9.9')

    # A restored conv[0] that ALREADY has the block, carrying a pre-upgrade version token
    # and a divergent per-session timestamp ("2020-01-01 00:00").
    restored_sys = Message(role=SYSTEM, content=_restored_conv0('0.57.5'))

    pool = _make_restore_pool()
    inst = create_main_agent_instance(
        pool=pool,
        instance_name='bug0589B',
        system_message_content='You are bug0589B. (restore: unused)',
        conversation=[restored_sys],
    )

    content = inst.conversation[0].content
    # Version re-stamped to the live value ...
    assert '- System: AgentCascade v9.9.9 — 2020-01-01 00:00' in content
    # ... the stale token is gone ...
    assert 'v0.57.5' not in content
    # ... and the divergent timestamp is preserved → surgical re-stamp, not a full rebuild.
    assert '2020-01-01 00:00' in content

    # Revert-proof: the healed header reaches the persisted/logged system message too
    # (mirrors test_root_agent_metadata_persist.test_restore_round_trip_gains_metadata).
    logged = _logged_system_contents(pool)
    assert logged, 'restore path must still log the initial system message'
    assert any('AgentCascade v9.9.9 — 2020-01-01 00:00' in c for c in logged), (
        'writer B heal must be reflected in the logged system message')
