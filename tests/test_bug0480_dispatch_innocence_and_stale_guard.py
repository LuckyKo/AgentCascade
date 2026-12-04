"""BUG_0480 regression tests: dispatch-innocence control + stale-daemon boot guard.

Per the audited report (AgentWorkspace/reports/bug0480-dispatch-findings.md), the
recurring empty ``propose_skill`` payloads were traced to a STALE DAEMON — a process
that imported the pre-0e98b1a4 ``anyOf`` schema at boot and was never restarted — not
to the dispatch chain. These tests lock both halves of the defense in:

T1 — dispatch-innocence CONTROL: a sloppy but non-empty model emission
     (``'{"name":"x","rating":5}"'`` — stray trailing quote) survives the
     normalization + validation segment with BOTH keys intact; it never degrades
     to ``{}``. Passes on the current tree by design (revert-proof control).
T3 — staleness guard: tool-module files whose mtime is newer than the process boot
     time are flagged with a loud, operator-actionable warning; the throttled
     re-check (maybe_check_stale_tool_modules) catches POST-boot edits — the real
     BUG_0480 timeline — and honors its interval; the guard stays silent on a
     fresh tree (hermetic scan set); and the wiring is source-locked at the boot
     site plus both session-revival sites. Fails without the guard, passes with it.

Hermetic: tmp_path + monkeypatch only, no real daemon, no network.
"""

import inspect
import os
import time

import pytest

from agent_cascade.exceptions import ToolArgumentValidationError
from agent_cascade.tools.utils import parse_tool_params
from agent_cascade.utils.utils import json_loads

# Sloppy model emission: a valid object followed by a stray trailing quote.
# Malformed as-is, but every non-empty key must survive normalization — the
# harness must never turn it into '{}' (that was the BUG_0480 signature).
SLOPPY_PAYLOAD = '{"name":"x","rating":5}"'


# ─────────────────────────────────────────────────────────────────────────────
# T1 — dispatch-innocence control (must PASS on the current tree)
# ─────────────────────────────────────────────────────────────────────────────


def test_t1_normalization_recovers_both_keys():
    """json_loads (the normalization layer) recovers name+rating from the sloppy payload."""
    recovered = json_loads(SLOPPY_PAYLOAD)
    assert isinstance(recovered, dict)
    assert recovered.get('name') == 'x'
    assert recovered.get('rating') == 5


def test_t1_gate_validation_keeps_both_keys():
    """The dispatch gate (BaseTool.validate_args, as ToolDispatcher calls it) keeps both keys.

    Segment of the traced path: normalization (json_loads inside
    _verify_json_format_args) → schema validation → parse_tool_params (what the
    tool's call() then does). Asserts both keys survive to the tool, not '{}'.
    """
    from agent_cascade.tools.custom.propose_skill import ProposeSkill

    tool = ProposeSkill()
    validated = tool.validate_args(SLOPPY_PAYLOAD)
    assert validated['name'] == 'x'
    assert validated['rating'] == 5

    parsed = parse_tool_params(validated)
    assert parsed['name'] == 'x'
    assert parsed['rating'] == 5


def test_t1_empty_payload_is_rejected_loudly_with_stale_note():
    """Contrast: empty arguments are rejected loudly — and the message is self-describing.

    Q5-C: when params parse to an empty dict, the missing-required error notes the
    empty arrival (typically a stale daemon / degenerate-grammar emission — also
    reachable from a programmatic validate_args({})). The validation OUTCOME is
    unchanged — still a ToolArgumentValidationError.
    """
    from agent_cascade.tools.custom.propose_skill import ProposeSkill

    tool = ProposeSkill()
    with pytest.raises(ToolArgumentValidationError) as exc_info:
        tool.validate_args('{}')
    msg = str(exc_info.value)
    assert 'missing required parameter' in msg
    assert 'arguments arrived empty ({})' in msg


# ─────────────────────────────────────────────────────────────────────────────
# T3 — stale-daemon boot guard (fails without the guard, passes with it)
# ─────────────────────────────────────────────────────────────────────────────


class _RecordingLogger:
    """Minimal logger stand-in — hermetic replacement for the module logger."""

    def __init__(self):
        self.warnings = []

    def warning(self, msg, *args):
        self.warnings.append(msg % args if args else msg)

    def debug(self, *args, **kwargs):
        pass


def test_t3_file_newer_than_boot_is_flagged_and_warned(tmp_path, monkeypatch):
    from agent_cascade import shared_init

    fake = tmp_path / 'fake_tool.py'
    fake.write_text('# fake tool module\n')
    future = time.time() + 3600
    os.utime(fake, (future, future))

    recorder = _RecordingLogger()
    monkeypatch.setattr(shared_init, 'logger', recorder)
    monkeypatch.setattr(shared_init, '_PROCESS_BOOT_TIME', time.time())

    stale = shared_init.check_stale_tool_modules(files=[fake])

    assert stale == [str(fake)]
    assert len(recorder.warnings) == 1
    warning = recorder.warnings[0]
    assert 'STALE' in warning
    assert str(fake) in warning
    assert 'restart the daemon' in warning


def test_t3_guard_silent_on_fresh_tree(tmp_path, monkeypatch):
    """A fresh process (nothing modified after boot) must NOT warn spuriously.

    Hermetic: scans an explicit tmp scan-set with mtimes pinned to the past instead
    of the developer's real working tree (which must never influence this test).
    """
    from agent_cascade import shared_init

    fresh = tmp_path / 'fresh_tool.py'
    fresh.write_text('# fresh tool module\n')
    past = time.time() - 3600
    os.utime(fresh, (past, past))

    recorder = _RecordingLogger()
    monkeypatch.setattr(shared_init, 'logger', recorder)
    monkeypatch.setattr(shared_init, '_PROCESS_BOOT_TIME', time.time())

    stale = shared_init.check_stale_tool_modules(files=[fresh])

    assert stale == []
    assert recorder.warnings == []


def test_t3_throttled_recheck_fires_then_honors_interval(tmp_path, monkeypatch):
    """maybe_check_stale_tool_modules catches POST-boot edits, then throttles.

    The boot-once check only sees edits in the sub-second import→check window; the
    real BUG_0480 timeline is boot 12:35 → disk edit 19:33 → failure 20:51. First
    call (throttle reset) must scan and warn about a post-boot file; an immediate
    second call within STALE_RECHECK_INTERVAL must be a no-op — no second scan.
    """
    from agent_cascade import shared_init

    fake = tmp_path / 'fake_tool.py'
    fake.write_text('# fake tool module\n')
    future = time.time() + 3600
    os.utime(fake, (future, future))

    recorder = _RecordingLogger()
    monkeypatch.setattr(shared_init, 'logger', recorder)
    monkeypatch.setattr(shared_init, '_PROCESS_BOOT_TIME', time.time())
    monkeypatch.setattr(shared_init, '_LAST_STALE_CHECK', 0.0)

    # Wrap the scan to keep it hermetic (tmp file only) while proving the wrapper
    # actually invokes the real check — one scan per allowed window, zero when
    # throttled.
    scans = []
    real_check = shared_init.check_stale_tool_modules

    def _spy_check(files=None):
        scans.append(files)
        return real_check(files=[fake])

    monkeypatch.setattr(shared_init, 'check_stale_tool_modules', _spy_check)

    shared_init.maybe_check_stale_tool_modules()          # throttle cold → scan
    assert len(scans) == 1
    assert len(recorder.warnings) == 1                    # post-boot file warned
    assert 'STALE' in recorder.warnings[0]
    assert str(fake) in recorder.warnings[0]

    shared_init.maybe_check_stale_tool_modules()          # within interval → no-op
    assert len(scans) == 1
    assert len(recorder.warnings) == 1


def test_t3_guard_is_wired_into_boot_and_session_revival_sites():
    """Source-level lock against wiring drift: the guard runs from
    initialize_infrastructure (the single shared daemon-init point used by both
    production launchers) AND the throttled re-check is called at the
    session-revival sites — load_session_from_log (main restore path) and
    _reattach_instance_log (snapshot/stack-swap restore, which bypasses the
    former). The guard must not migrate to a per-turn path or vanish from any site.
    """
    from agent_cascade import shared_init
    from agent_cascade.pool.session_io import SessionIOMixin

    boot_src = inspect.getsource(shared_init.initialize_infrastructure)
    assert 'check_stale_tool_modules()' in boot_src

    load_src = inspect.getsource(SessionIOMixin.load_session_from_log)
    assert 'maybe_check_stale_tool_modules()' in load_src

    reattach_src = inspect.getsource(SessionIOMixin._reattach_instance_log)
    assert 'maybe_check_stale_tool_modules()' in reattach_src
