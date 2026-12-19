"""Warm-reuse idle-dismissal policy: a long-but-finite window, and is_root governs exemption.

History: BUG_0265 exempted the warm-reuse Security instances from idle reaping entirely so
the KV/prompt-prefix stayed hot (a cold re-seed costs a cache MISS). BUG_0330 extended the
same permanent exemption to the warm Compressor and warm compaction Reviewer. BUG_0646 found
that a permanent-by-name exemption leaks one zombie per warm name per server lifetime, so it
replaced the exemption with a *long, finite* window (``warm_agent_idle_timeout_seconds``).
BUG_0645 replaced ``parent_instance is None`` as the "session root" test with the
authoritative ``is_root`` marker, so the now-parentless warm/quick instances are no longer
wrongly protected.

These tests pin the current policy:
- a warm-reuse name inside its long window is NOT idle; past the window it IS reclaimable;
- only ``is_root`` is exempt from idle dismissal regardless of activity;
- a parentless-but-not-root instance (e.g. a quick job) is still reclaimable;
- non-warm system agents still use the separate (shorter) system-agent timeout.

Mirrors the mock-pool shape of
``test_bug1_bug6_bug4_8_slot_deadlock.py::test_idle_checker_skips_preserved_sleeping_agent``.
"""

import time
from unittest.mock import MagicMock, patch

import pytest

from agent_cascade.agent_instance import AgentInstance, AgentState
from agent_cascade.llm.schema import Message
from agent_cascade.pool.idle_manager import IdleManager
from agent_cascade.settings import WARM_AGENT_IDLE_TIMEOUT, WARM_REUSE_INSTANCE_NAMES


def _idle_eligible(
    name: str,
    agent_class: str = 'security',
    idle_for: float = 10_000.0,
    parent_instance: str | None = 'Main',
    is_root: bool = False,
) -> AgentInstance:
    """An instance idle-eligible in EVERY respect except the knobs the caller tweaks.
    ``idle_for`` seconds of inactivity, an optional parent/root marker. Defaults leave it
    far past every timeout, non-root, with a parent, so a warm name's only distinguishing
    feature is its name."""
    return AgentInstance(
        instance_name=name,
        agent_class=agent_class,
        conversation=[Message(role='system', content='sys')],
        created_at=time.monotonic(),
        last_activity=time.monotonic() - idle_for,
        latest_marker_index=0,
        parent_instance=parent_instance,
        is_root=is_root,
    )


def _manager(*instances: AgentInstance, warm_timeout: float = WARM_AGENT_IDLE_TIMEOUT) -> IdleManager:
    """IdleManager wired to a MagicMock pool: not on the active stack, not halted. Built via
    ``__new__`` (same as the existing _is_idle tests) to skip __init__. All timeout settings are
    real numbers so ``idle_secs < timeout`` never compares against an auto-created Mock child.
    The warm default comes from the live setting constant, never a hardcoded number."""
    pool = MagicMock()
    pool.instances = {inst.instance_name: inst for inst in instances}
    pool._execution.active_stack = []
    pool.is_instance_halted.return_value = False
    pool.settings = MagicMock(
        idle_timeout_seconds=60.0,
        system_agent_idle_timeout_seconds=300.0,
        warm_agent_idle_timeout_seconds=warm_timeout,
    )
    manager = IdleManager.__new__(IdleManager)
    manager.pool = pool
    return manager


class TestWarmReuseIdleWindow:
    """Warm-reuse names get their OWN long window, not a permanent exemption (BUG_0646)."""

    @pytest.mark.parametrize('reuse_name', sorted(WARM_REUSE_INSTANCE_NAMES))
    def test_warm_reuse_name_within_window_not_idle(self, reuse_name):
        inst = _idle_eligible(reuse_name, idle_for=WARM_AGENT_IDLE_TIMEOUT - 60.0)
        assert inst.state == AgentState.IDLE
        # Inside the long window: reclaimable in every other way, but the timer has not expired.
        assert _manager(inst)._is_idle(reuse_name) is False

    @pytest.mark.parametrize('reuse_name', sorted(WARM_REUSE_INSTANCE_NAMES))
    def test_warm_reuse_name_past_window_is_idle(self, reuse_name):
        inst = _idle_eligible(reuse_name, idle_for=WARM_AGENT_IDLE_TIMEOUT + 60.0)
        assert inst.state == AgentState.IDLE
        # Past the long window the reaper finally reclaims a genuinely-idle warm instance.
        assert _manager(inst)._is_idle(reuse_name) is True

    @pytest.mark.parametrize('reuse_name', sorted(WARM_REUSE_INSTANCE_NAMES))
    def test_warm_timeout_read_from_settings_env(self, reuse_name):
        """The window is read from ``pool.settings.warm_agent_idle_timeout_seconds`` (which is
        env-backed), not hardcoded: shrink the setting and the same instance flips to idle."""
        inst = _idle_eligible(reuse_name, idle_for=WARM_AGENT_IDLE_TIMEOUT - 60.0)
        assert _manager(inst)._is_idle(reuse_name) is False  # still inside the real window
        # Shrink the window below the instance's idle time -> now reclaimable.
        assert _manager(inst, warm_timeout=10.0)._is_idle(reuse_name) is True


class TestRootIsTheOnlyPermanentExemption:
    """is_root is the single authoritative never-dismiss marker (BUG_0645)."""

    def test_true_root_never_idle(self):
        inst = _idle_eligible('Main', parent_instance=None, is_root=True, idle_for=10_000.0)
        assert _manager(inst)._is_idle('Main') is False

    def test_parentless_non_root_is_still_reclaimable(self):
        # A quick-job-style parentless instance (not root) must stay idle-eligible; the old
        # ``parent_instance is None`` guard wrongly protected these too.
        inst = _idle_eligible('job-quick_solo', parent_instance=None, is_root=False,
                              idle_for=10_000.0)
        assert _manager(inst)._is_idle('job-quick_solo') is True


class TestNonReuseStillReclaimable:
    """The warm window must not disable idle reclamation for any other instance."""

    def test_non_reuse_instance_can_still_be_idle(self):
        inst = _idle_eligible('Compressor_3', agent_class='compressor', idle_for=10_000.0)
        assert inst.state == AgentState.IDLE
        # System-agent timeout path (300s), not the warm window: name not in the warm set.
        with patch('agent_cascade.pool.idle_manager.IdleManager._is_system_agent', return_value=True):
            assert _manager(inst)._is_idle('Compressor_3') is True
