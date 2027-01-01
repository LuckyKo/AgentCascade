from agent_cascade.log import _AppLoggerProxy
import os
import re
import time
from typing import Optional, Union

from agent_cascade.async_shell import _detect_file_redirect, _elapsed_for_task
from agent_cascade.async_shell_pkg.task import trim_command_echo
from agent_cascade.operation_manager.shell import (MAX_SHELL_TIMEOUT, ON_WINDOWS,
                                                  RESTRICTED_OUTSIDE_MSG, ShellMixin)
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.settings import (ASYNC_SHELL_DEFAULT_TIMEOUT, AUTO_ASYNC_TIMEOUT_THRESHOLD,
                                    DEFAULT_AUTO_ASYNC_HEARTBEAT, SAFE_MODE_AUTO_RAM_FLOOR_MB,
                                    SAFE_MODE_AUTO_VRAM_FLOOR_MB, WAIT_CMD_DEFAULT_TIMEOUT, WAIT_CMD_MAX_TIMEOUT,
                                    WAIT_CMD_POLL_INTERVAL)
from agent_cascade.tool_utils import truncate_with_spillover
from agent_cascade.tools.base import BaseTool, register_tool
from agent_cascade.exceptions import ToolArgumentValidationError
from agent_cascade.tools.schema_common import tool_params
from agent_cascade import settings as _ac_settings

logger = _AppLoggerProxy()


# BUG_0425: advertised ONLY when settings.TOOL_DRY_RUN_ENABLED is on (see the advertisement
# block near the end of this module), so with the flag OFF (default) the dry_run key never
# enters the shell_cmd schema and the default call paths stay byte-identical to before. Text
# byte-identical to file_ops._DRY_RUN_DESC (the canonical source); duplicated here deliberately
# to avoid pulling the large file_ops module and its whole tool-registration import graph into
# shell_cmd's import chain just for one constant string.
_DRY_RUN_DESC = ('When true, preview the concrete effect (diff / affected files / sizes) WITHOUT '
                 'changing anything. No mutation, no backup, no approval. Requires '
                 'TOOL_DRY_RUN_ENABLED to be advertised.')


def _has_real_wait_for_message(pool) -> bool:
    """True only when pool is a real MessageQueueMixin with a working wait_for_message.

    Guards the queue-driven ``__wait`` path: unit tests wire a bare ``MagicMock`` as
    ``agent_pool``, for which ``hasattr(pool, 'wait_for_message')`` is True and calling it
    would return a truthy MagicMock (breaking the timeout/cap tests). The isinstance check
    forces those mock pools down the polling fallback path.
    """
    # Lazy import: importing agent_cascade.pool at module top closes a circular
    # agents→tools→pool→agents cycle (pool/core.py imports agent_cascade.agents),
    # breaking any entry point that imports `agent_cascade.agents` first
    # (e.g. tests/agents/*). Only needed at call time here.
    from agent_cascade.pool.message_queue import MessageQueueMixin
    return isinstance(pool, MessageQueueMixin) and callable(getattr(pool, 'wait_for_message', None))


_TOOL_ID_RE_CACHE = {}


def _tool_id_re(tool_id):
    """Compiled regex matching 'Tool ID: <exact id>' followed by a non-digit boundary.

    Anchors BOTH sides of the number so a short id never matches a longer one that merely
    starts with it (e.g. tool_id=1 must NOT match "Tool ID: 12"). The leading 'Tool ID: '
    prefix anchors the start of the number; the (?=\\D|$) lookahead asserts the character
    after the full id is a non-digit or end-of-string. This handles both real formats:
      - heartbeat (tracker.py): "...Tool ID: {id} | ..."  → space after id
      - completion (tracker.py): "⟨shell_cmd completed⟩ Tool ID: {id}\\n..." → newline after id
    A trailing-space anchor would match heartbeats but break completions, so the non-digit
    boundary is used instead.
    """
    pat = _TOOL_ID_RE_CACHE.get(tool_id)
    if pat is None:
        pat = re.compile(r'Tool ID: ' + str(int(tool_id)) + r'(?=\D|$)')
        _TOOL_ID_RE_CACHE[tool_id] = pat
    return pat


def _polling_wait(task, tool_id: int, agent_name: str, timeout: float, pool) -> str:
    """Busy-poll fallback for ``__wait`` when the pool lacks a real wait_for_message.

    This is the ORIGINAL polling loop (moved verbatim into a helper so it is not duplicated
    inline in the queue-driven path). It sleeps WAIT_CMD_POLL_INTERVAL and returns on
    completion or ANY new stdout/stderr line, or the timeout string after `timeout` seconds.
    """
    import time as _time
    start_time = _time.time()
    poll_interval = WAIT_CMD_POLL_INTERVAL

    with task._lock:
        last_stdout_len = len(task.stdout_lines)
        last_stderr_len = len(task.stderr_lines)

    while True:
        # Check for timeout
        elapsed = _time.time() - start_time
        remaining = timeout - elapsed
        if remaining <= 0:
            task_elapsed = _elapsed_for_task(task)
            return (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - No new output "
                    f"(timeout after {timeout:.0f}s, elapsed {task_elapsed:.0f}s).")

        # Sleep briefly before next poll (use smaller interval near timeout)
        sleep_time = min(poll_interval, remaining)
        _time.sleep(sleep_time)

        # Check task state
        with task._lock:
            is_completed = task.completed
            rc = task.return_code

        if is_completed:
            task_elapsed = _elapsed_for_task(task)
            return (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - Process completed "
                    f"(exit code {rc}, elapsed {task_elapsed:.0f}s).")

        with task._lock:
            # Collect new output since last check
            new_stdout = list(task.stdout_lines[last_stdout_len:])
            new_stderr = list(task.stderr_lines[last_stderr_len:])
            last_stdout_len = len(task.stdout_lines)
            last_stderr_len = len(task.stderr_lines)

        if new_stdout or new_stderr:
            # Format output similar to heartbeat style
            lines = new_stdout + new_stderr
            output_text = '\n'.join(line.rstrip('\r\n') for line in lines)
            truncated = ShellCmd._truncate_shell_message(output_text, agent_name, pool)
            task_elapsed = _elapsed_for_task(task)
            return f"⟨shell_cmd wait⟩ Tool ID: {tool_id} (elapsed {task_elapsed:.0f}s)\n{truncated}"


_UNKNOWN_MODEL_IDS = frozenset({'', 'unknown model', None})

# BUG_0161: a freed model whose process uptime spans the whole command was (re)loaded
# within the start window — the command's own on-demand (JIT) load, not a concurrent session.
# Only applied when elapsed_s exceeds this tolerance (short commands always VOID conservatively).
_SAFE_MODE_START_LOAD_TOLERANCE_S = 5.0


def _resident_ids(models):
    """Model ids from a probe result, dropping placeholders the endpoint could not name."""
    return {m.get('id') for m in (models or [])
            if isinstance(m, dict) and m.get('id') not in _UNKNOWN_MODEL_IDS}


def _safe_mode_violation(resident_before, resident_after, elapsed_s, *,
                         unloaded_models=None, owner_model=None):
    """Classify a broken safe-mode "cards are free" guarantee (BUG_0150/BUG_0161).

    ``resident_before`` / ``resident_after`` are :func:`state_ops.probe_resident_models`
    results — a list of ``{'id', 'uptime_s'}``, or ``None`` when the endpoint cannot report
    residency. ``elapsed_s`` is how long the command ran.

    ``unloaded_models`` is the residency probe taken just BEFORE the pre-command unload — the
    set safe mode freed — or ``None`` when it could not be read. ``owner_model`` is the model
    id the caller's own session holds. Together they are the ATTRIBUTION scope: only a model
    that was freed (or is the caller's own) reappearing proves a concurrent session took the
    cards back (BUG_0153). A model that was never resident before the unload is the command's
    OWN load (BUG_0161) and must not void the run.

    Returns ``(kind, text)``:
      ``(None, '')``                    — verified: nothing was resident after the unload and
                                          nothing came back while the command ran.
      ``('unknown', '')``               — the endpoint cannot report residency; make no claim.
      ``('resident_at_start', text)``   — models were STILL loaded right after the pre-command
                                          unload (pinned, or governed by another control plane),
                                          so the cards were never free.
      ``('reloaded', text)``            — a model safe mode freed came back mid-command.
                                          ``uptime_s`` is the model process's own uptime, so
                                          ``elapsed - uptime`` is *when* it came back ("T+Ns").
      ``('command_loaded', text)``   — a freed model's process uptime spans (nearly) the whole
                                          command (``elapsed - min_uptime <= TOLERANCE``), i.e. it was
                                          (re)loaded within the start window by the command's own
                                          on-demand (JIT) load into the VRAM safe mode freed.
                                          Informational, NOT void.
      ``('self_loaded', text)``         — a model safe mode never freed appeared; that is the
                                          command's own load (informational, NOT void).
      ``('unattributed_load', text)``   — a model appeared and the freed set is unknown, so
                                          self-load cannot be distinguished from contention;
                                          informational, NOT void.

    Pure function: the caller does the probing and the note formatting.
    """
    if resident_before is None or resident_after is None:
        return 'unknown', ''
    if resident_before:
        names = ', '.join(sorted({m.get('id') or 'unknown model' for m in resident_before}))
        return 'resident_at_start', (
            f'local model(s) {names} were still resident right after the pre-command unload, so '
            'the cards were never free (pinned model, or a control plane this endpoint does not '
            'govern). Any result that needed free VRAM/RAM is VOID.')
    if not resident_after:
        return None, ''

    after = [m for m in resident_after if isinstance(m, dict)]
    names = ', '.join(sorted({m.get('id') or 'unknown model' for m in after}))

    # BUG_0161: a model appearing mid-command is NOT automatically contention. Only the
    # return of a model safe mode actually freed (the pre-unload residency set, plus the
    # caller's own model) proves a concurrent session took the cards back (BUG_0153).
    snapshot_ids = _resident_ids(unloaded_models)
    protected = set(snapshot_ids)
    if owner_model:
        protected.add(owner_model)
    returned = [m for m in after if m.get('id') in protected]
    if returned:
        returned_names = ', '.join(sorted({m.get('id') or 'unknown model' for m in returned}))
        uptimes = [m.get('uptime_s') for m in returned
                   if isinstance(m.get('uptime_s'), (int, float))]
        # BUG_0161: if the freed model's process uptime spans (nearly) the whole command,
        # it was (re)loaded within the start window — the command's own on-demand (JIT)
        # load into the VRAM safe mode freed, not a concurrent session. Only applies when
        # the command ran long enough for the discrimination to be meaningful.
        if uptimes and isinstance(elapsed_s, (int, float)) and elapsed_s > _SAFE_MODE_START_LOAD_TOLERANCE_S:
            min_uptime = min(uptimes)
            if min_uptime >= elapsed_s - _SAFE_MODE_START_LOAD_TOLERANCE_S:
                return 'command_loaded', (
                    f'local model(s) {returned_names} were (re)loaded T+{max(0.0, elapsed_s - min_uptime):.0f}s '
                    f'into the command (process uptime {min_uptime:.0f}s vs command duration {elapsed_s:.0f}s), '
                    "consistent with the command's own on-demand load into the VRAM safe mode freed — "
                    'a concurrent load inside the start window cannot be ruled out. The freed cards '
                    'were available and used, so the run is NOT voided. Verify free VRAM yourself '
                    'only if the result depends on it.')
            when = f'T+{max(0.0, elapsed_s - min_uptime):.0f}s'
            return 'reloaded', (
                f'local model(s) {returned_names} were loaded again {when} into the command by a '
                'concurrent session, so safe mode did NOT have the cards to itself. Any result '
                'that needed free VRAM/RAM is VOID; re-run with the cards free.')
        return 'reloaded', (
            f'local model(s) {returned_names} were resident again when the command finished, so a '
            'concurrent session reloaded them mid-run. Any result that needed free VRAM/RAM is '
            'VOID; re-run with the cards free.')

    # No freed model came back. Only claim "the command's own load" when the freed set was
    # readable and every appeared model has a name — otherwise the attribution is unknown.
    names_readable = all(m.get('id') not in _UNKNOWN_MODEL_IDS for m in after)
    snapshot_known = unloaded_models is not None and (not unloaded_models or bool(snapshot_ids))
    if snapshot_known and names_readable:
        return 'self_loaded', (
            f'local model(s) {names} were loaded during the command, but none of them was '
            'resident before safe mode freed the cards and none is this session\'s own model, '
            'so this is the command\'s own load (expected). The models safe mode freed stayed '
            'free. If the command itself needed the whole GPU, verify free VRAM yourself.')
    return 'unattributed_load', (
        f'local model(s) {names} were loaded while the command ran, but the load cannot be '
        'attributed (the command\'s own load or a concurrent session), so the result is not '
        'voided. Verify free VRAM/RAM yourself if the result depends on it.')


@register_tool('shell_cmd', allow_overwrite=True)
class ShellCmd(BaseTool):
    """Execute a shell command (auto-approved for safe read-only commands like find/dir/ls, requires user approval for everything else)."""

    name = 'shell_cmd'
    description = TOOL_METADATA['shell_cmd']['description']
    parameters = tool_params(
        # BUG_0024: reject unknown keys loudly (e.g. the legacy 'async_mode' after the
        # execution_mode rename) instead of silently running with defaults. BaseTool
        # converts the rejection into a friendly "unknown parameter(s) ..." ValueError.
        properties={
            'command': {
                'type': 'string',
                'description': TOOL_METADATA['shell_cmd']['parameters']['command']
            },
            'justification': {
                'type': 'string',
                'description': TOOL_METADATA['shell_cmd']['parameters']['justification']
            },
            'cwd': {
                'type': 'string',
                'description': TOOL_METADATA['shell_cmd']['parameters']['cwd']
            },
            'timeout': {
                'type': 'integer',
                'minimum': 1,
                'description': TOOL_METADATA['shell_cmd']['parameters']['timeout']
            },
            'execution_mode': {
                'type': ['string', 'null'],
                'enum': ['auto', 'sync', 'async', 'safe', None],
                'description': TOOL_METADATA['shell_cmd']['parameters']['execution_mode']
            },
            'heartbeat_interval': {
                'type': 'integer',
                'minimum': -1,
                'default': -1,
                'description': TOOL_METADATA['shell_cmd']['parameters']['heartbeat_interval']
            },
            'tool_id': {
                'type': ['integer', 'string'],
                'description': TOOL_METADATA['shell_cmd']['parameters']['tool_id']
            }
        },
        required=['command'],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    def _is_restricted(self, agent_name: str) -> bool:
        """True if the calling agent instance is system-invoked (restricted shell).

        Delegates to ShellMixin._agent_is_restricted — pass self so it can resolve
        self.agent_pool via the same logic as the sync path in shell.py.
        """
        # ShellMixin._agent_is_restricted expects (self, agent_name) where self has .agent_pool
        return ShellMixin._agent_is_restricted(self, agent_name)

    @staticmethod
    def _truncate_shell_message(text: str, agent_name: str, agent_pool) -> str:
        """Truncate __wait output using mid-truncation with spillover.

        The __wait path reads raw lines directly from the task (not pre-truncated
        like heartbeats), so it needs its own truncation pass. Uses the same
        shell_char_limit as other async shell output paths for consistency.
        """
        if not text:
            return ''
        try:
            llm_cfg = getattr(agent_pool, 'llm_cfg', {}) if agent_pool else {}
            char_limit = llm_cfg.get('shell_char_limit', 2048) if isinstance(llm_cfg, dict) else 2048
            base_dir = agent_pool.operation_manager.base_dir if agent_pool and hasattr(agent_pool,
                                                                                       'operation_manager') else None
            if base_dir and char_limit > 0:
                return truncate_with_spillover(
                    text,
                    char_limit,
                    instance_name=agent_name,
                    tool_name='shell_cmd_async',
                    base_dir=base_dir,
                    operation_mode='mid',
                )
        except Exception as e:
            logger.debug(f"[shell_cmd] _truncate_shell_message failed for {agent_name}: {e}")
        return text

    def dms_bound(self, tool_args, instance):
        """Holder-DMS bound for shell_cmd: the hard ceiling MAX_SHELL_TIMEOUT.

        The sync path blocks up to this bound (operation_manager/shell.py proc.wait). The boundary
        carries it with the marker so the holder-side DMS shields a legitimately-bounded sync shell
        for exactly its real ceiling and no longer (t292 — replaces the old scattered marker write).
        Async shell_cmd returns from _call_tool immediately (the holder parks in SLEEPING, excluded by
        state), so this bound only ever applies to the genuinely-blocking sync path.
        """
        return float(MAX_SHELL_TIMEOUT)

    def pre_validate_args(self, params):
        # Normalize to a dict up front so the alias coercion below works on BOTH input
        # shapes. The production path hands us a fresh dict (ToolDispatcher deep-copies
        # args), but direct callers may pass a JSON string or their own dict — never mutate
        # a caller's dict in place. Unparseable/non-dict input becomes {} so that
        # _verify_json_format_args reports the missing 'command' as a normal tool error.
        if isinstance(params, str):
            from agent_cascade.utils.utils import json_loads
            try:
                params = json_loads(params)
            except Exception:
                params = None
            if not isinstance(params, dict):
                params = {}

        # BUG_0024 (defence in depth): the schema rejects unknown keys (e.g. the legacy
        # 'async_mode' after the execution_mode rename). The common case is coerced with a
        # nudge so the caller succeeds on the first retry; anything else unknown errors loudly
        # instead of silently running sync. Returned as an ERROR string (via call()'s except
        # clause) so the model sees it as a normal tool result rather than a crash line.
        if 'async_mode' in params and 'execution_mode' not in params:
            v = params['async_mode']
            # The legacy async_mode was a boolean flag; reject non-bool values loudly
            # instead of silently coercing "false" -> True via bool().
            if not isinstance(v, bool):
                raise ToolArgumentValidationError(
                    f"'async_mode' must be a boolean (true/false), got: {v!r}",
                    tool_name=self.name, reason='type_mismatch',
                )
            params = dict(params)
            del params['async_mode']
            params['execution_mode'] = 'async' if v else 'sync'
            logger.info("shell_cmd: coerced legacy alias 'async_mode' -> 'execution_mode'=%s",
                        params['execution_mode'])
        return params

    @staticmethod
    def _resolve_run_async(mode: str, timeout, threshold) -> bool:
        """Pure decision: should a shell_cmd run in background (async) mode?

        ``mode`` is the caller's execution_mode ALREADY normalized (absent / None → 'auto').
        Explicit 'async' always backgrounds. Otherwise (auto) the command backgrounds ONLY
        when a positive threshold is set and the caller's timeout strictly exceeds it — a
        threshold of 0 (or negative) disables auto-async entirely, so long jobs run blocking
        sync. 'sync' / 'safe' never auto-async here ('safe' is dispatched separately). This is
        the whole auto-async rule in one place so it can be tested without spawning a shell.
        """
        if mode == 'async':
            return True
        return (mode == 'auto' and timeout is not None
                and threshold is not None and threshold > 0 and timeout > threshold)

    @staticmethod
    def _control_command_guard(command: str) -> Optional[str]:
        """Return the error if a control command is used without a tool_id, else None."""
        if command in ShellMixin._CONTROL_COMMANDS or command.startswith(ShellMixin._CONTROL_HEARTBEAT_PREFIX):
            return f"[shell_cmd] Control command '{command}' requires a tool_id. Launch a shell first, then use the returned tool_id."
        return None

    def _truncate_early_output(self, early_output, llm_cfg, agent_name, context_label) -> Optional[str]:
        """Join early output, truncating via spillover when a base_dir is available.

        Returns None when early_output is falsy; otherwise returns the joined
        (possibly truncated) text — including an empty string, which callers
        must distinguish from None via `is not None`.
        """
        if not early_output:
            return None
        output_text = '\n'.join(early_output)
        try:
            base_dir = self.agent_pool.operation_manager.base_dir if self.agent_pool and hasattr(
                self.agent_pool, 'operation_manager') else None
            if base_dir:
                char_limit = llm_cfg.get('shell_char_limit', 2048) if isinstance(llm_cfg, dict) else 2048
                output_text = truncate_with_spillover(
                    output_text,
                    char_limit,
                    instance_name=agent_name,
                    tool_name='shell_cmd',
                    base_dir=base_dir,
                    operation_mode='mid',
                )
        except Exception as e:
            logger.debug(f"[shell_cmd] truncate_with_spillover failed in {context_label} for {agent_name}: {e}")
        return output_text

    def _resolve_auto_async_threshold(self) -> int:
        """Read the auto-async timeout threshold (seconds) from LIVE pool settings.

        Falls back to the module constant (AUTO_ASYNC_TIMEOUT_THRESHOLD) when no pool, no
        settings, or no field is present (tool-registry-less / standalone use). Read at CALL
        time, not import time, so a UI change takes effect on the next shell_cmd without a
        restart. Production pools always carry a real int here (PoolSettings field, coerced
        by the config handler), so the constant fallback is the only path a non-int reaches.
        """
        settings = getattr(getattr(self, 'agent_pool', None), 'settings', None)
        value = getattr(settings, 'auto_async_timeout_threshold', None)
        # A real PoolSettings field is always an int. Fall back to the module constant for
        # None (absent) AND for any non-int (a MagicMock auto-child int()-resolves to 1,
        # which would silently async-ify every command > 1s — never a production value).
        if value is None or not isinstance(value, int):
            return AUTO_ASYNC_TIMEOUT_THRESHOLD
        return value

    def call(self, params: Union[str, dict], **kwargs) -> str:
        try:
            params = self.validate_args(params)
        except ValueError as e:
            return f"ERROR: {e}"
        command = params['command']
        justification = params.get('justification')
        cwd = params.get('cwd', '.')
        timeout = params.get('timeout')  # None means use default (30s sync / 3600s async)
        # BUG_0425: dry_run defaults to False so every existing call path is byte-identical; the
        # schema only advertises it when settings.TOOL_DRY_RUN_ENABLED is on.
        dry_run = params.get('dry_run', False)

        # BUG_0053/0092: reject POSIX tools / PowerShell cmdlets on Windows hosts early.
        dialect_err = ShellCmd._check_windows_dialect(command)
        if dialect_err:
            return dialect_err

        # ── Parse execution parameters ──────────────────────────────
        # execution_mode is a tri-state parameter ('auto'/'sync'/'async'). 'auto' is the default and
        # is also what omission/null maps to (jsonschema default does not inject, so absence arrives as None):
        #   auto/None/absent → async iff timeout exceeds the configured threshold (live pool
        #                      setting `auto_async_timeout_threshold`, default 60; 0 disables)
        #   sync             → force blocking, never auto-async (even for long timeouts)
        #   async            → force background regardless of timeout
        mode = params.get('execution_mode') or 'auto'  # None/absent → 'auto'
        is_auto = (mode == 'auto')
        run_safe = (mode == 'safe')
        # BUG_0723: threshold is read LIVE from pool settings (fallback to the module constant)
        # so a UI change applies without a restart; explicit modes win via _resolve_run_async.
        run_async = ShellCmd._resolve_run_async(mode, timeout, self._resolve_auto_async_threshold())
        heartbeat_interval = float(params.get('heartbeat_interval', -1))
        tool_id = params.get('tool_id')

        # Auto-async mode: only when execution_mode is auto/omitted/null AND timeout exceeds threshold
        if run_async and is_auto:
            logger.info(f"Auto-async mode triggered for shell_cmd: timeout={timeout}s")
            # Default heartbeat for auto-async unless explicitly set
            if 'heartbeat_interval' not in params:
                heartbeat_interval = DEFAULT_AUTO_ASYNC_HEARTBEAT

        # Convert tool_id to int if provided as a string number
        if tool_id is not None:
            try:
                tool_id = int(tool_id)
            except (ValueError, TypeError):
                raise ValueError(f"tool_id must be a numeric value, got: {tool_id!r}")

        # Resolve the runtime agent instance name early so the __help branch below can
        # render the correct restricted/normal banner. Nothing else here depends on it.
        agent_name = self._get_agent_name(kwargs)

        # ── __help: informational, works for ALL agents (incl. restricted). ──
        # Checked before the justification-required check and before control-command routing
        # so it needs no `justification` and is unambiguous even if a tool_id is also passed.
        if command.strip().lower() == '__help':
            return ShellMixin._format_help(restricted=self._is_restricted(agent_name))

        # Validate justification is required for non-control commands.
        # Note: Control commands are detected here and routed before auto-async logic applies.
        # Even if a control command's timeout exceeds the auto-async threshold, it won't trigger auto-async mode.
        # When tool_id is provided, route to _handle_control_command which handles both
        # __control commands (__kill, __status, etc.) and stdin input (any other text).
        has_tool_id = tool_id is not None

        if not has_tool_id and not justification:
            raise ValueError("'justification' is required for shell_cmd unless using control commands with tool_id")

        # ── Handle control commands + stdin input for existing async shells (takes priority) ──
        if has_tool_id:
            return self._handle_control_command(
                agent_name=agent_name,
                tool_id=tool_id,
                command=command,
                heartbeat_interval=heartbeat_interval,
            )

        # ── System agents never take safe mode. ─────────────────────────
        # The Security advisor and the Compressor hold the endpoint EXCLUSIVELY while
        # they run, so unloading the model around their own verification command frees
        # nothing nobody else is using — and unload_all_models destroys the CALLER's
        # resident KV as collateral (the parent then pays a full model reload plus a
        # full prompt reprocess, for a command that costs milliseconds). Identified
        # through the shared system-agent predicate (IdleManager._is_system_agent over
        # STABLE_SYSTEM_PROMPT_CLASSES), the same one used for idle timeouts; local
        # import keeps the agents→tools→pool import cycle closed (see
        # _has_real_wait_for_message).
        from agent_cascade.pool.idle_manager import IdleManager
        pool = self.agent_pool
        instance = self._get_instance(agent_name) if pool else None
        _system_agent = instance is not None and IdleManager._is_system_agent(instance.agent_class)
        if _system_agent and run_safe:
            logger.info("shell_cmd: system agent '%s' holds the endpoint exclusively — "
                        'downgrading execution_mode=%s to sync (no unload, no KV save/restore)',
                        agent_name, mode)

        # ── AUTO RAM floor: force safe when free system RAM is critically low. ──
        # 'auto' only (explicit sync/async/safe win). Takes precedence over auto-async — a command
        # about to OOM the box must not run unmonitored in the background. Capability gate mirrors
        # _execute_safe's GATE A; probe targets the HELD endpoint; best-effort (see state_ops.ram_vram_pressure).
        # BUG_0100: skip the RAM-floor safe-mode force for auto-approved (read-only) commands —
        # they are lightweight by definition and the model unload/reload overhead is wasted.
        if is_auto and not run_safe and not _system_agent \
                and not ShellMixin._is_safe_readonly_shell_command(command):
            from agent_cascade.state_ops import (resolve_held_endpoint, is_autoloader_endpoint,
                                                 is_state_save_capable, ram_vram_pressure)
            from agent_cascade.operation_manager import _queue_tool_warning
            last_ep = getattr(instance, '_last_endpoint_config', None) if instance else None
            if instance is not None and is_state_save_capable(last_ep):
                held = resolve_held_endpoint(pool, instance)
                if held and is_autoloader_endpoint(held['api_base']):
                    settings = getattr(pool, 'settings', None)
                    ram_floor = getattr(settings, 'safe_mode_auto_ram_floor_mb', SAFE_MODE_AUTO_RAM_FLOOR_MB) if settings else SAFE_MODE_AUTO_RAM_FLOOR_MB
                    vram_floor = getattr(settings, 'safe_mode_auto_vram_floor_mb', SAFE_MODE_AUTO_VRAM_FLOOR_MB) if settings else SAFE_MODE_AUTO_VRAM_FLOOR_MB
                    press = ram_vram_pressure(held['api_base'], ram_floor, vram_floor)
                    if press['force_safe']:
                        run_safe = True
                        run_async = False
                        logger.info('Auto safe-mode: free RAM %s MB < floor %s MB',
                                    press['ram_free_mb'], ram_floor)
                    elif press['low_vram_gpus']:
                        _queue_tool_warning(
                            pool, agent_name,
                            f"[shell_cmd] low free VRAM on GPU(s) {', '.join(map(str, press['low_vram_gpus']))}: "
                            f"consider execution_mode='safe' if you run any command that may use significant VRAM.")

        # BUG_0425: forward dry_run ONLY when truthy to the internal dispatchers. A default
        # (dry_run=False) call forwards no dry_run kwarg — byte-identical to pre-BUG_0425, so the
        # strict-signature dispatcher doubles are not broken; dry_run=True still forwards it.
        om_kwargs = {'dry_run': True} if dry_run else {}
        # ── Async mode: launch new background shell ────────────────
        if run_async:
            # Validate control commands aren't used without tool_id
            err = self._control_command_guard(command)
            if err:
                return err
            return self._launch_async(
                agent_name=agent_name,
                command=command,
                justification=justification,
                cwd=cwd,
                timeout=timeout,
                heartbeat_interval=heartbeat_interval,
                **om_kwargs,
            )

        # ── Sync mode (default): blocking execution ────────────────
        # Mirror the async-branch guard: a control command without tool_id must not
        # fall through to real shell execution (e.g. `__kill` would run as a literal).
        err = self._control_command_guard(command)
        if err:
            return err
        # Parallel-batch guard KV hints (plan kv-batch-guard-shellcmd §3.2.3): the dispatch loop
        # tells us whether this call is the FIRST / LAST guard-needing shell_cmd in the batch, so
        # the Security advisor can SKIP the save (non-first) and DEFER the restore (non-last) and
        # share ONE save/restore across a CSSSSC run. Defaults True keep every non-batch path and
        # every non-guard shell_cmd byte-identical to today. Threaded per-call via kwargs (never
        # shared instance state) so nested/parallel agents cannot cross-contaminate their batches.
        guard_is_first = bool(kwargs.get('is_first_guard', True))
        guard_is_last = bool(kwargs.get('is_last_guard', True))
        if run_safe and not _system_agent:  # system agents already logged the downgrade
            return self._execute_safe(
                agent_name=agent_name,
                command=command,
                justification=justification,
                cwd=cwd,
                timeout=timeout,
                guard_is_first=guard_is_first,
                guard_is_last=guard_is_last,
                **om_kwargs,
            )
        return self._execute_sync(
            agent_name=agent_name,
            command=command,
            justification=justification,
            cwd=cwd,
            timeout=timeout,
            guard_is_first=guard_is_first,
            guard_is_last=guard_is_last,
            **om_kwargs,
        )

    # ────────────────────────────────────────────────────────────────
    def _get_tracker(self):
        """Get the AsyncShellTracker from the agent pool."""
        if self.agent_pool and hasattr(self.agent_pool, '_async_shell_tracker'):
            return self.agent_pool._async_shell_tracker
        return None

    # ────────────────────────────────────────────────────────────────
    @staticmethod
    def _validate_command_input(command: str, timeout: int) -> str | None:
        """Validate command length and timeout before execution.

        Args:
            command: Shell command string to validate.
            timeout: Timeout value or None (uses default).

        Returns:
            Error message string if validation fails, None otherwise.
        """
        from agent_cascade.operation_manager.shell import MAX_SHELL_TIMEOUT

        # Command length check uses the standard char_limit; caller should pass effective limit.
        # This method focuses on timeout validation only — command length is checked inline
        # where char_limit is available (it depends on agent_pool config).
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0 or
                                    timeout > MAX_SHELL_TIMEOUT):
            return f"ERROR: Invalid timeout value: {timeout}. Must be a positive integer between 1 and {MAX_SHELL_TIMEOUT}."
        return None

    # ────────────────────────────────────────────────────────────────
    # BUG_0057: `| head` / `| tail` pipe stages are STRIPPED (not denied) on all platforms.
    # AgentCascade already truncates shell output with spillover, so the trailing filter is
    # redundant — but stripping silently changes which bytes survive (last-N → first-N+spill),
    # so a note is emitted to keep the model honest about what it saw.
    _HEAD_TAIL_STRIP_NOTE = ("[note] stripped '| head'/'| tail' pipe stage(s); "
                              'output truncated with spillover instead.')

    @staticmethod
    def _strip_note(was_stripped: bool) -> str:
        """Return the strip note (with trailing newline) if pipes were stripped, else ''."""
        return ShellCmd._HEAD_TAIL_STRIP_NOTE + '\n' if was_stripped else ''

    # BUG_0053/0092: POSIX text tools and PowerShell cmdlets unavailable in cmd.exe.
    # BUG_0264: extended with the Unix file-manipulation commands (mv/cp/rm/cat/ls/…)
    # that otherwise fall through to raw execution and fail with the bare cmd.exe
    # "'X' is not recognized" error.
    # head/tail are already handled by _strip_head_tail_pipes (stripped, not rejected).
    # Values are the cmd.exe replacement command, or None when there is no equivalent.
    # Intentionally conservative: only Unix-only command names are listed — never a valid
    # cmd.exe builtin (find, more, mkdir, rmdir, type, dir, copy, move, del), which would
    # turn the guardrail into a false rejection of a working command.
    _WINDOWS_POSIX_TOOLS = {
        'grep': 'findstr',
        'awk': None,
        'sed': None,
        # BUG_0264: Unix file-manipulation commands with a direct cmd.exe equivalent.
        'mv': 'move',
        'cp': 'copy',
        'rm': 'del',
        'cat': 'type',
        'ls': 'dir',
        'which': 'where',
        # No cmd.exe equivalent — the error suggests a Python snippet / grep·read_file tools.
        'wc': None,
        'chmod': None,
        'chown': None,
        'ln': None,
        'touch': None,
        'basename': None,
        'dirname': None,
        'tee': None,
        'diff': None,
        'xargs': None,
        'less': None,
    }
    _WINDOWS_PS_CMDLETS = {
        'select-string': 'findstr',
        'select-object': None,
        'where-object': 'findstr',
        'tee-object': None,
    }
    # A stage that invokes PowerShell is exempt: its quoted text is PowerShell's
    # program text, not cmd.exe's.
    _WINDOWS_PS_HOSTS = ('powershell', 'pwsh')

    @staticmethod
    def _dialect_hint(alt: str | None) -> str:
        """Advice slot: the cmd.exe replacement plus general guidance, or an honest
        statement that no equivalent exists."""
        if alt is not None:
            return (f"Use '{alt}' instead. For complex text processing, prefer the "
                    'grep/read_file tools or write a Python snippet.')
        return ('There is no cmd.exe equivalent — use a Python snippet or the '
                'grep/read_file tools.')

    @staticmethod
    def _split_command_stages(command: str) -> list[str]:
        """Split a command into stages on UNQUOTED ``|``, ``||``, ``&&``, ``;`` and ``&``.

        Quote state is tracked first, so a separator inside a single- or double-quoted
        argument (e.g. ``python -c "...'| head'..."``) is string data, not a stage boundary —
        same invariant as :meth:`ShellCmd._strip_head_tail_pipes` (BUG_0060). A lone ``&``
        IS a separator because cmd.exe treats it as a command separator (``dir & grep x``
        really does invoke grep); redirection fragments it produces (``2>&1`` → a ``1`` stage)
        are harmless here because this feeds :meth:`_stage_command_name`, not a rejoin.

        Known misses, accepted as low value: a path-qualified invocation
        (``C:\\bin\\grep.exe``), a wrapper-named invocation (``cmd /c "grep x"``,
        ``start /b grep x`` — the wrapper is the command position) and an unbalanced apostrophe
        in an unquoted argument (``git commit -m it's broken | grep x``) which opens a quote
        that never closes, hiding later stages. Same single-quote model as the BUG_0060 invariant
        in :meth:`ShellCmd._strip_head_tail_pipes`.
        """
        stages = []
        cur = ''
        quote = None
        i = 0
        n = len(command)
        while i < n:
            ch = command[i]
            if quote:
                cur += ch
                if ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
                cur += ch
            elif ch in ('|', '&'):
                # All of '|', '||', '&' and '&&' are command separators in cmd.exe.
                if command[i + 1:i + 2] == ch:
                    i += 1  # consume the second half of the two-char operator
                stages.append(cur)
                cur = ''
            elif ch == ';':
                stages.append(cur)
                cur = ''
            else:
                cur += ch
            i += 1
        stages.append(cur)
        return stages

    @staticmethod
    def _stage_command_name(stage: str) -> str | None:
        """Return the lowercased command name a stage invokes, or None for an empty stage.

        Leading ``-flag`` tokens are skipped (e.g. ``-E``, ``-i``), matching the
        stage-inspection rule already used by :meth:`ShellCmd._strip_head_tail_pipes`.
        Surrounding quotes are stripped so ``"Select-String"`` still identifies.
        """
        for token in stage.split():
            token = token.strip('"\'')
            if not token or token.startswith('-'):
                continue
            return token.lower()
        return None

    @staticmethod
    def _check_windows_dialect(command: str) -> str | None:
        """BUG_0053/0092: reject POSIX tools and PowerShell cmdlets on Windows hosts.

        cmd.exe has no grep/awk/sed and no PowerShell cmdlets. Returns an error message
        naming the cmd.exe equivalent, or None if the command is clean.

        Only the command name of each stage is matched (:meth:`_split_command_stages` +
        :meth:`_stage_command_name`), so the tool name appearing as an argument, a flag
        or a string literal is NOT flagged: ``git grep``, ``git log --grep=fix``,
        ``type grep.txt``, ``findstr /i grep file.txt`` and
        ``python -c "print('sed is a stream editor')"`` all pass. A stage that invokes
        ``powershell``/``pwsh`` is skipped (its quoted text is PowerShell's program, not
        cmd.exe's), while the other stages of the same command are still checked.

        The message reuses cmd.exe's own failure wording
        (``'X' is not recognized as an internal or external command``) so
        ``tool_loop_detect`` classifies a missed dialect error as a failing output.
        """
        if not ON_WINDOWS or not command:
            return None
        stages = ShellCmd._split_command_stages(command)
        names = [ShellCmd._stage_command_name(st) for st in stages]
        for name in names:
            if name is None or name in ShellCmd._WINDOWS_PS_HOSTS:
                continue  # a powershell/pwsh stage: its quoted text is PowerShell's program
            if name in ShellCmd._WINDOWS_POSIX_TOOLS:
                return (f"ERROR: '{name}' is not recognized as an internal or external command "
                        f"on this Windows host (cmd.exe). "
                        f"{ShellCmd._dialect_hint(ShellCmd._WINDOWS_POSIX_TOOLS[name])}")
            if name in ShellCmd._WINDOWS_PS_CMDLETS:
                display = '-'.join(w.capitalize() for w in name.split('-'))
                return (f"ERROR: '{display}' is not recognized as an internal or external command "
                        f"on this Windows host (cmd.exe) — it is a PowerShell cmdlet. "
                        f"{ShellCmd._dialect_hint(ShellCmd._WINDOWS_PS_CMDLETS[name])}")
        return None

    # BUG_0200: curl's %{...} write-out format strings are mangled by cmd.exe
    # (the %% escape convention collides with curl's %{var} syntax). Advisory only.
    _CURL_FORMAT_HINT = (
        '[note] curl -w "%{...}" write-out format strings are unreliable on this '
        'Windows host — cmd.exe mangles the %% escapes, so %{http_code} prints '
        'literally. For a status probe, prefer python -c "import urllib.request; '
        '..." or drop -w and check the exit code + response body.\n'
    )

    @staticmethod
    def _curl_format_hint(command: str) -> str:
        """BUG_0200: advisory hint for curl %{...} write-out format strings on Windows.

        Returns a single-line ``[note]`` hint (with trailing newline) when:
        - running on a Windows host (``ON_WINDOWS``), AND
        - some stage invokes ``curl``, AND
        - the command contains ``%{``.

        Returns ``''`` otherwise. Detection-only; the command is never rewritten.
        """
        if not ON_WINDOWS or not command:
            return ''
        names = [ShellCmd._stage_command_name(st) for st in ShellCmd._split_command_stages(command)]
        if 'curl' not in names:
            return ''
        if '%{' not in command:
            return ''
        return ShellCmd._CURL_FORMAT_HINT

    @staticmethod
    def _execution_notes(command: str, was_stripped: bool) -> str:
        """Combine the pipe-strip note and the curl format hint into a single prefix."""
        return ShellCmd._strip_note(was_stripped) + ShellCmd._curl_format_hint(command)

    @staticmethod
    def _redirect_watchdog_note(command: str, effective_timeout: Union[int, float]) -> str:
        """Advisory for a file-redirected async launch (advisory only; never a block).

        A file-redirected async run is exempt from the stall watchdog — only the hard
        timeout stops it and ``__status`` shows no console progress. Detection-only via
        ``_detect_file_redirect`` (the SAME detector the tracker's exemption uses, so the
        note can never drift from what actually runs). Returns a single-line ``[note]``
        (with trailing newline) when a file redirect is detected, ``''`` otherwise.
        """
        target = _detect_file_redirect(command)
        if not target:
            return ''
        return (
            f'[note] Output is redirected to {target!r}, so the stall watchdog is '
            f'disabled for this run and __status will show no console progress; only '
            f'the hard timeout ({effective_timeout}s), or a manual __kill, can stop it.\n'
        )

    @staticmethod
    def _strip_head_tail_pipes(command: str) -> tuple[str, bool]:
        """Strip post-``|`` ``head``/``tail`` stages from a shell command.

        Returns ``(stripped_command, was_stripped)``. Only post-first pipe stages are
        inspected (case-insensitive, skipping leading ``-flag`` tokens, so ``head -n 5``,
        ``tail --lines=10`` and ``HEAD`` all match). ``head``/``tail`` as the FIRST stage or
        as a git arg (e.g. ``git show-ref --head``) is NOT stripped. The leading
        ``cd <path> &&`` / ``;`` prefix is handled via :meth:`ShellMixin._strip_cd_prefix`
        for consistency with the safe classifier, and re-attached to the result so the
        executed command still changes directory first.

        Surviving stages are rejoined with ``' | '`` (no naive ``str.replace``). If stripping
        would leave no runnable stage (e.g. a malformed leading-pipe command like ``| head``),
        the original command is returned unchanged with ``was_stripped=False`` so normal
        classification/approval handles it.

        BUG_0060: only UNQUOTED ``|`` are treated as pipeline separators. A ``|`` inside a
        single- or double-quoted argument (e.g. ``python -c "...'| head'..."``) is string data,
        not a stage boundary, and is left untouched so the command is not corrupted.
        """
        if not command:
            return command, False
        cmd = ShellMixin._strip_cd_prefix(command.strip())
        cd_prefix = ''
        if cmd != command.strip():
            sep_match = re.search(r'\s*(&&|;)\s*', command.strip())
            if sep_match:
                prefix = command.strip()[:sep_match.start()].strip()
                if prefix.lower().startswith('cd'):
                    cd_prefix = f"{prefix} && "
        # BUG_0060: split only on UNQUOTED '|'. A naive cmd.split('|') breaks commands like
        # `python -c "...'| head'..."` where '|' appears inside a quoted string literal — the
        # rejoin below then splits the string in half (SyntaxError). Pipes inside single or
        # double quotes are argument data, not shell pipeline separators.
        stages = []
        cur = ''
        quote = None
        for ch in cmd:
            if quote:
                cur += ch
                if ch == quote:
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
                cur += ch
            elif ch == '|':
                stages.append(cur)
                cur = ''
            else:
                cur += ch
        stages.append(cur)
        surviving = [stages[0]]
        was_stripped = False
        for stage in stages[1:]:
            tokens = stage.strip().split()
            first_cmd = None
            for tok in tokens:
                if tok.startswith('-'):
                    continue
                first_cmd = tok.lower()
                break
            if first_cmd in ('head', 'tail'):
                was_stripped = True
            else:
                surviving.append(stage)
        if not was_stripped:
            return command, False
        stripped_body = ' | '.join(s.strip() for s in surviving).strip()
        if not stripped_body:
            # Nothing left to run — leave the original command for normal handling.
            return command, False
        return f"{cd_prefix}{stripped_body}", was_stripped

    # ────────────────────────────────────────────────────────────────
    def _launch_async(
        self,
        agent_name: str,
        command: str,
        justification: str,
        cwd: str,
        timeout: int,
        heartbeat_interval: float,
        dry_run: bool = False,
    ) -> str:
        """Launch a shell command in the background and return immediately.

        Args:
            agent_name: Owner agent name
            command: Shell command string
            justification: Why this command is needed
            cwd: Working directory
            timeout: Timeout override (None = default 3600s for async)
            heartbeat_interval: Seconds between heartbeats (-1 = only on completion)

        Returns:
            Response string with tool_id and PID, or completion result if command finished quickly.
        """
        # ── Strip `| head` / `| tail` pipe stages (BUG_0057): the base command runs,
        #    output is truncated with spillover instead. No early return — the (possibly
        #    rewritten) command flows through to classification and execution. ──
        command, was_stripped = ShellCmd._strip_head_tail_pipes(command)

        # ── Resolve cwd using the same resolver as file tools ────────
        try:
            from agent_cascade.utils.tool_path_resolver import resolve_tool_path
            resolved_cwd = resolve_tool_path(cwd, mode='rw', agent_pool=self.agent_pool)
        except Exception as e:
            return f"ERROR: Invalid working directory: {str(e)}"

        # ── Input validation: mirror sync mode checks (before approval) ──
        char_limit = 2048
        if hasattr(self, 'agent_pool') and self.agent_pool:
            llm_cfg = getattr(self.agent_pool, 'llm_cfg', {})
            char_limit = llm_cfg.get('shell_char_limit', char_limit)
        elif self.cfg.get('shell_char_limit'):
            char_limit = self.cfg.get('shell_char_limit')

        if len(command) > char_limit:
            return f"ERROR: Command exceeds maximum length of {char_limit} characters."

        timeout_error = ShellCmd._validate_command_input(command, timeout)
        if timeout_error is not None:
            return timeout_error

        # Default timeout for async mode is much longer (ASYNC_SHELL_DEFAULT_TIMEOUT, 1 hour).
        # Computed before the approval gate so tool_args can expose it to the security guard.
        effective_timeout = timeout if timeout else ASYNC_SHELL_DEFAULT_TIMEOUT

        # ── Approval gate: mirror sync mode logic (§4.4) ───────────────
        # `strict` is the unchanged read-only bool and is the ONLY thing the
        # restricted-agent gate may consult (D5). The widened decision comes from
        # the shared entry point. Async gets the approval widening but NOT
        # ownership attribution — the command has not run yet here; ownership is
        # Phase 2 (mark on completion in the tracker), documented in shell.py.
        strict = ShellMixin._is_safe_readonly_shell_command(command)

        # ── Restricted (system-invoked) agents: hard-reject non-read-only commands. ──
        if self._is_restricted(agent_name):
            if not strict:
                return ('REJECTED: Command not allowed for system agents. '
                        'Only read-only filesystem/git commands are permitted. '
                        'Use __help to see allowed commands.')
            # SEC-06 (restricted exfil): mirror the operation_manager gate (shell.py) — a
            # system-invoked agent has no human in the loop, so it must not reach the
            # network. Conditionally-safe commands (curl / python / python3) are
            # network-capable even in their "read-only" form (curl GET is a network read;
            # a `python -c` can import a network module the marker set does not cover,
            # e.g. ftplib / http.client / httpx). Deny them regardless of arg-scoping.
            if ShellMixin._primary_is_network_capable(command):
                return ('REJECTED: Network access (curl/python) is not allowed for system '
                        'agents. Only read-only filesystem/git commands are permitted.')

        # Widened decision. A test stub whose operation_manager is a MagicMock cannot
        # produce a real (bool, list) decision; fall back to the strict bool so such
        # stubs keep their prior behaviour. Real pools get the new-file allowance.
        # BUG_0081: AgentPool.operation_manager is legitimately None when the pool was
        # constructed without one (pool/core.py injects it, default None) — treat a
        # missing advisor as "no widened evaluation" instead of crashing the async launch.
        _op_mgr = getattr(self.agent_pool, 'operation_manager', None) if self.agent_pool else None
        if _op_mgr is not None:
            try:
                _decision = _op_mgr.evaluate_shell_command_safety(
                    command, cwd, agent_name, resolved_cwd=resolved_cwd)
            except AttributeError:
                # Test stub (or partial pool) whose operation_manager lacks the widened
                # decision API — fall back to the strict bool so such stubs keep their
                # prior behaviour.
                _decision = (strict, [])
        else:
            _decision = (strict, [])
        if isinstance(_decision, tuple) and len(_decision) == 2:
            is_safe, _new_file_targets = _decision
        else:
            is_safe, _new_file_targets = strict, []

        # BUG_0667 (defense-in-depth, demotion-only): mirror the sync path. A
        # refusal-shaped justification demotes auto-approval to manual review. Set
        # BEFORE the `if not is_safe:` block below so a restricted (system-invoked)
        # agent — which has no human in the loop — fails closed via its own reject
        # (RESTRICTED_OUTSIDE_MSG) rather than calling request_user_approval.
        justification_refuses = ShellMixin._justification_negates_action(justification)
        if justification_refuses:
            is_safe = False

        # BUG_0425: dry-run returns the command-echo preview via the AUTHORITATIVE execution
        # site (operation_manager.execute_shell_command, which echoes + resolves cwd + redirect
        # targets, then returns BEFORE its own gate/spawn). Placed after the restricted-agent
        # rejection (security still enforced) and before the approval block + tracker.launch below,
        # so neither request_user_approval NOR the process spawn runs — no process is ever started.
        if dry_run:
            if _op_mgr is not None:
                return _op_mgr.execute_shell_command(
                    command=command,
                    justification=justification,
                    agent_name=agent_name,
                    cwd=cwd,
                    execution_mode='async',
                    dry_run=True,
                )
            return '[shell_cmd] Dry-run unavailable (no operation_manager attached).'

        if not is_safe:
            # Fail closed for restricted (system-invoked) agents: the strict gate above
            # only rejects structurally unsafe commands; the widened decision can still
            # deny a read-only one (cd target outside the allowed roots). A system agent
            # has no human in the loop, so REJECT rather than prompt — request_user_approval
            # would block until timeout and (Security guard) nest another security check.
            if self._is_restricted(agent_name):
                return RESTRICTED_OUTSIDE_MSG
            description = (f"⚠️ **SECURITY WARNING**: This is a host shell command running in async (background) mode. "
                           f"It can potentially bypass folder restrictions!\n\n"
                           f"**CWD**: {resolved_cwd}\n"
                           f"**Execute Shell Command**:\n```bash\n{command}\n```\n"
                           f"**Justification**: {justification}")
            # BUG_0667 (Fix 3'): surface that a refusal-shaped justification — not the
            # command itself — is what pulled this read-only command out of auto-approval.
            if justification_refuses:
                description += ('\n\n⛔ Denied auto-approval: your justification appears to '
                                'refuse this action — confirm manually.')

            approved, reason = self.agent_pool.operation_manager.request_user_approval(
                agent_name=agent_name,
                tool_name='shell_cmd',
                tool_args={
                    'command': command,
                    'justification': justification,
                    'cwd': cwd,
                    'execution_mode': 'async',
                    'timeout': effective_timeout,
                },
                description=description,
            )

            if not approved:
                return f"REJECTED: {reason}"
            justification_text = reason
        else:
            justification_text = ''

        tracker = self._get_tracker()
        if tracker is None:
            return '[shell_cmd] Async shell not available (tracker not initialized).'

        # Respect user toggle for console window popup
        console_window = True
        if self.agent_pool and hasattr(self.agent_pool, '_enable_async_shell_console_window'):
            console_window = bool(self.agent_pool._enable_async_shell_console_window)

        # Opt-out override (e.g. test harnesses): force no console window regardless of pool state.
        # Does NOT change production defaults — only takes effect when this env var is set truthy.
        if os.getenv('AGENT_CASCADE_DISABLE_ASYNC_SHELL_CONSOLE_WINDOW', '').strip() not in ('', '0', 'false', 'False'):
            console_window = False

        start_time = time.time()
        try:
            tool_id, pid, early_output, completed_early, return_code = tracker.launch(
                agent_name=agent_name,
                command=command,
                heartbeat_interval=heartbeat_interval,
                timeout=effective_timeout,
                cwd=resolved_cwd,
                console_window=console_window,  # Respect user toggle
            )
        except ValueError as e:
            return f"[shell_cmd] {e}"

        # Case 1: Command completed very quickly — return completion result directly
        if completed_early:
            elapsed = time.time() - start_time
            rc = return_code if return_code is not None else 0
            status = 'success' if (rc == 0) else f"exit code {rc}"
            approval_line = 'AUTO-APPROVED\n' if is_safe else 'APPROVED\n'
            if not is_safe and justification_text:
                approval_line += f"Security Justification: {justification_text}\n"
            strip_note = ShellCmd._execution_notes(command, was_stripped)
            result = (f"⟨shell_cmd completed⟩ Tool ID: {tool_id} | PID: {pid}\n"
                      f"{approval_line}"
                      f"{strip_note}"
                      f"Completed in {elapsed:.1f} s ({status}).\n")
            # Append early output if available (truncate if large)
            truncated = self._truncate_early_output(early_output, llm_cfg, agent_name, 'early completion')
            if truncated is not None:
                result += f"\nOutput:\n{truncated}"
            return result

        # Case 2 & 3: Still running — return launched message, with early output appended if available
        console_line = 'A console window has been opened for inspection (Windows).\n' if console_window else ''
        approval_line = 'AUTO-APPROVED\n' if is_safe else 'APPROVED\n'
        if not is_safe and justification_text:
            approval_line += f"Security Justification: {justification_text}\n"
        strip_note = ShellCmd._execution_notes(command, was_stripped)
        redirect_note = ShellCmd._redirect_watchdog_note(command, effective_timeout)
        launched_msg = (
            f"⟨shell_cmd launched⟩ Tool ID: {tool_id} | PID: {pid}\n"
            f"{approval_line}"
            f"{strip_note}"
            f"{redirect_note}"
            f"Command running in background.\n"
            f"Command: `{trim_command_echo(command)}`\n"
            f"Heartbeat interval: {heartbeat_interval}s\n"
            f"Timeout: {effective_timeout}s\n"
            f"{console_line}"
            f"You can manage this shell by calling shell_cmd with tool_id={tool_id}:\n"
            f"  - __status → check current status and recent output\n"
            f"  - __kill → terminate the process\n"
            f"  - __ctrl_c → send interrupt signal\n"
            f"  - __wait → wait until next heartbeat (similar to simply stoping as you will be woken up by the heartbeat response)\n"
            f"  - __heartbeat=N → update heartbeat interval (N seconds)\n"
            f"  - any other text → send as stdin input to the running command\n"
            f"Before your final message, terminate any still-running async shells you are done with (`__kill` with tool_id={tool_id}) — otherwise you will sleep until the process completes or its timeout passes.")

        # Append early output if available (Case 2, truncate if large)
        truncated = self._truncate_early_output(early_output, llm_cfg, agent_name, 'launched msg')
        if truncated is not None:
            launched_msg += f"\n\nInitial output:\n{truncated}"

        return launched_msg

    # ────────────────────────────────────────────────────────────────
    def _handle_control_command(
        self,
        agent_name: str,
        tool_id: int,
        command: str,
        heartbeat_interval: float,
    ) -> str:
        """Handle control commands for an existing async shell task.

        Args:
            agent_name: Owner agent name
            tool_id: Task identifier to reference
            command: Control command text (__kill, __status, etc.) or stdin input
            heartbeat_interval: Override heartbeat interval if applicable

        Returns:
            Response string with the result of the control operation.
        """
        tracker = self._get_tracker()
        if tracker is None:
            return '[shell_cmd] Async shell not available (tracker not initialized).'

        # Parse special command prefixes
        if command == '__kill':
            return tracker.kill_task(agent_name, tool_id) or 'No action taken.'
        elif command == '__status':
            return tracker.get_status(agent_name, tool_id) or 'No status available.'
        elif command.startswith('__heartbeat='):
            try:
                new_interval = float(command.split('=')[1])
                return tracker.update_heartbeat(agent_name, tool_id, new_interval) or 'No action taken.'
            except (ValueError, IndexError):
                return f"[shell_cmd] Invalid heartbeat value in command: {command}"
        elif command == '__ctrl_c':
            return tracker.send_ctrl_c(agent_name, tool_id) or 'No action taken.'
        elif command == '__wait':
            # If there's no known task, fail fast.
            task = tracker._get_task(agent_name, tool_id)

            if task is None:
                # BUG_0061: the live task may already have been reaped after completion.
                # Fall back to the bounded completed-run record so a late __wait returns
                # the buffered output instead of dropping it. Only when the id is genuinely
                # unknown (no live task AND no completed record) do we report not-found —
                # and we keep the "No running shell found" substring for that terminal case.
                run = tracker._get_completed_run(agent_name, tool_id)
                if run is not None:
                    rc = run.get('return_code')
                    elapsed = run.get('elapsed', 0.0) or 0.0
                    output = run.get('output')
                    body = (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - Process already completed "
                            f"(exit code {rc}, elapsed {elapsed:.0f}s).")
                    if output:
                        body += f"\n\nOutput:\n{output}"
                    return ShellCmd._truncate_shell_message(body, agent_name, self.agent_pool)
                # RC4 softening: a follow-up __wait can race task cleanup right before the
                # completion USER message lands; keep the "No running shell found" substring.
                return (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - No running shell found "
                        f"(may have just completed — watch for the completion message).")

            # Read initial state under lock to avoid race with tracking thread.
            # All AsyncShellTask shared state must be accessed under task._lock
            # (see async_shell.py line 245 for locking discipline documentation).
            with task._lock:
                is_completed = task.completed
                rc = task.return_code

            if is_completed:
                elapsed = _elapsed_for_task(task)
                return (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - Process already completed "
                        f"(exit code {rc}, elapsed {elapsed:.0f}s).")

            with task._lock:
                # Determine wait timeout based on the task's heartbeat_interval.
                # When heartbeats are configured, wait up to that interval (capped at WAIT_CMD_MAX_TIMEOUT).
                # When no heartbeats (-1), use WAIT_CMD_DEFAULT_TIMEOUT so __wait still pauses meaningfully.
                if task.heartbeat_interval > 0:
                    timeout = min(task.heartbeat_interval, WAIT_CMD_MAX_TIMEOUT)
                else:
                    timeout = WAIT_CMD_DEFAULT_TIMEOUT

            # Queue-driven wait (v2 wake-up contract): block until ANY message is queued for
            # this agent, then inspect the FRONT of the queue. If it is THIS tool_id's shell
            # heartbeat/completion → consume it and return verbatim (the tracker already
            # advanced task.last_heartbeat_sent_pos, so no duplication — RC3 preserved).
            # Otherwise → return a default wake-up string and leave the queue untouched; the
            # normal drain (engine/core.py:2320) delivers all remaining messages in sequence.
            # We do NOT hold task._lock across the queue wait — all task locks above are released first.
            pool = self.agent_pool

            def _is_our_shell_msg(m):
                if isinstance(m, str):
                    text = m
                else:
                    try:
                        text = str(m)
                    except Exception as e:
                        # Non-string message whose __str__ failed — treat as "not ours".
                        logger.debug('[shell_cmd] _is_our_shell_msg: failed to str() message: %s', e)
                        return False
                if not text.startswith('⟨shell_cmd'):
                    return False
                # Boundary-anchored match so tool_id=1 does NOT consume tool_id 12's message.
                return bool(_tool_id_re(tool_id).search(text))

            if _has_real_wait_for_message(pool):
                msg = pool.wait_for_message(agent_name, timeout, consume_predicate=_is_our_shell_msg)
                if msg is None:
                    # Genuine timeout / terminated — empty queue. Existing string (unchanged).
                    task_elapsed = _elapsed_for_task(task)
                    return (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - No new output "
                            f"(timeout after {timeout:.0f}s, elapsed {task_elapsed:.0f}s).")
                if _is_our_shell_msg(msg):
                    # Front message was THIS tool's shell msg → already consumed by the primitive.
                    return str(msg)
                # Front message is something else (user/system/other-tool) → it was only peeked,
                # still queued. Return default wake-up; normal drain delivers it in sequence.
                return (f"⟨shell_cmd wait⟩ Tool ID: {tool_id} - "
                        f"Woken by queued message (not this shell). Check your message queue.")

            # Fallback: pool lacks a real wait_for_message (e.g. MagicMock in unit tests).
            return _polling_wait(task, tool_id, agent_name, timeout, self.agent_pool)
        else:
            # Send as stdin input to the running process
            return tracker.send_input(agent_name, tool_id, command) or f"Input sent [Tool ID: {tool_id}]."

    # ────────────────────────────────────────────────────────────────
    def _execute_sync(
        self,
        agent_name: str,
        command: str,
        justification: str,
        cwd: str,
        timeout: int,
        guard_is_first: bool = True,
        guard_is_last: bool = True,
        dry_run: bool = False,
    ) -> str:
        """Execute a shell command synchronously (blocking).

        Args:
            agent_name: Owner agent name
            command: Shell command string
            justification: Why this command is needed
            cwd: Working directory
            timeout: Timeout override (None = default 30s)

        Returns:
            Command output or error message.
        """
        # ── Strip `| head` / `| tail` pipe stages (BUG_0057): the base command runs,
        #    output is truncated with spillover instead. The rewritten command flows to
        #    execute_shell_command so the classifier sees the same string that executes. ──
        command, was_stripped = ShellCmd._strip_head_tail_pipes(command)

        # Get the truncation limit from agent/tool options
        char_limit = 2048
        if hasattr(self, 'agent_pool') and self.agent_pool:
            llm_cfg = getattr(self.agent_pool, 'llm_cfg', {})
            char_limit = llm_cfg.get('shell_char_limit', char_limit)
        elif self.cfg.get('shell_char_limit'):
            char_limit = self.cfg.get('shell_char_limit')

        result = self.agent_pool.operation_manager.execute_shell_command(
            command=command,
            justification=justification,
            agent_name=agent_name,
            cwd=cwd,
            char_limit=int(char_limit),
            timeout=timeout,
            execution_mode='sync',
            guard_is_first=guard_is_first,  # batch hints: tell the advisor to skip-save / defer-restore
            guard_is_last=guard_is_last,
            dry_run=dry_run,
        )
        note = ShellCmd._execution_notes(command, was_stripped)
        return f"{note}{result}"

    # ────────────────────────────────────────────────────────────────
    # safe execution_mode: free local model RAM/VRAM around a blocking command.
    # ────────────────────────────────────────────────────────────────
    def _get_instance(self, agent_name: str) -> Optional['AgentInstance']:
        """Resolve the caller AgentInstance from the pool, or None if absent.

        ``_get_agent_name`` can return 'unknown', so the None check in the caller is
        required, not decorative.
        """
        try:
            return self.agent_pool.get_instance(agent_name)
        except Exception:
            return None

    def _execute_safe(
        self,
        agent_name: str,
        command: str,
        justification: str,
        cwd: str,
        timeout: int,
        guard_is_first: bool = True,
        guard_is_last: bool = True,
        dry_run: bool = False,
    ) -> str:
        """Blocking execution that frees local model RAM/VRAM around the command.

        Order (per the safe-mode plan): save KV state BEFORE the security guard, unload
        the local model immediately before Popen, restore after. Degrades to plain sync
        when the caller's endpoint isn't state-save-capable.

        KV save/restore is FORCED ON for the command window regardless of the global
        "State KV Save/Restore" toggle (a pure system-agent checkpoint setting, off by
        default) — that is the whole point of safe mode: unload the model, run the
        command, restore KV with no reprocessing. The per-instance ``_safe_mode_kv``
        override (set/cleared here) is ORed into the engine's save/restore gates via
        ``state_ops.kv_save_effectively_enabled``. The model-release (unload) is ungated.

        A restore is only attempted when a fresh snapshot exists: if this call's own save
        failed/timed out and no Security advisor owns the label, the post-command restore is
        skipped (loading an arbitrarily old snapshot would silently replace a warm cache with
        a stale one); RAM safety still wins, so the unload is not rolled back. The advisor
        path keeps its stable-label restore — the advisor saved under the same label and the
        state FILE survives.

        BUG_0150: the unload is a one-shot action, so the "cards are free" guarantee is
        VERIFIED, not assumed — residency is probed right after the unload and again when the
        command returns (before the restore loads our own model). If models were still loaded
        after the unload, or came back mid-command (another session reloading them), the note
        says the guarantee was broken and the results are void. Endpoints that cannot report
        residency make no claim at all.

        BUG_0152: a failed ``POST /v1/unload_all`` (the autoloader returns 500 and keeps the
        model tracked when it could not verify the tree drain) is NOT reported as "unloaded".
        When residency is also unverifiable the note says the unload failed and the results are
        void, rather than asserting a release that never happened.

        BUG_0161: the mid-command check is scoped to ATTRIBUTION, not "any model appeared".
        Residency is snapshotted before the unload too; only a model that safe mode freed (or
        the caller's own model) coming back means a concurrent session took the cards. A model
        that was never resident before the unload is the command's own load (e.g. a harness that
        POSTs to the autoloader to JIT-load the model under test) and produces an informational
        ``[safe] NOTE``, never a VOID.

        Delivery: the assembled ``[safe]`` note is queued onto the instance's ``_tool_warnings``
        via ``_queue_tool_warning`` — drained as a trailing ``<system-notification>`` block by
        ``CompressionHandler``, NOT pre-pended to the command output. It reports both the command
        window (``elapsed``) and the full safe-mode cost (``total_s``: save + gate + unload +
        command + KV restore), plus conditional low-RAM advice when free RAM is below the floor.
        """
        instance = self._get_instance(agent_name)
        pool = self.agent_pool

        # ── GATE A: caller-endpoint capability. No fixed ports anywhere. ──
        ep = getattr(instance, '_last_endpoint_config', None) if instance else None
        from agent_cascade.state_ops import is_state_save_capable
        capable = bool(is_state_save_capable(ep))

        # ── Advisor suppression: one boolean gating ONLY the save. ──
        # When the Security advisor will run it owns the KV save/restore on the SAME
        # label, so safe mode must not double-save. Read pool.auto_security with the
        # same default-True-when-missing semantics as the auto_security read in
        # approval.py so the tool and the guard can't disagree. The decision comes
        # from the SHARED instance entry point (same as the sync/async gates) —
        # calling it on pool.operation_manager means `self` is that operation_manager,
        # so we pass NO explicit self argument.
        advisor_will_run = bool(getattr(pool, 'auto_security', True)) and \
            not pool.operation_manager.evaluate_shell_command_safety(command, cwd, agent_name)[0]

        # Safe mode forces KV save/restore ON for this window regardless of the checkpoint
        # toggle (see docstring + state_ops.kv_save_effectively_enabled). Set before
        # execute_shell_command (which triggers the approval/security window) and cleared in
        # the finally below.
        if instance is not None:
            with instance._state_lock:
                instance._safe_mode_kv = True

        saved = freed = False
        restored = False
        # The number the agent must budget: safe-mode entry (KV save) through KV restore, i.e. the
        # tax on top of a normal sync command. `elapsed` below stays the command-window duration —
        # `_safe_mode_violation`'s T+Ns attribution arithmetic depends on that narrower meaning.
        safe_t0 = time.monotonic()
        total_s = None
        ram_free_mb = None
        ram_floor = None   # resolved in E2 below; initialised here so the advice compare is always bound
        # BUG_0150: the unload is a one-shot action — nothing stops another session from
        # reloading the model one second later. Verify the guarantee instead of asserting it:
        # probe residency right after the unload (cards actually free?) and again when the
        # command returns (did they stay free?). Both probes are best-effort; None means the
        # endpoint cannot report residency and no claim is made.
        # BUG_0161: also snapshot residency BEFORE the unload, so the note can tell a model
        # safe mode freed coming back (real contention, BUG_0153) from a model the command
        # itself loaded (expected — that is what a harness driving the autoloader does).
        resident_pre_unload = resident_before = resident_after = None
        watch_t0 = None
        elapsed = None
        # BUG_0152: the autoloader answers 500 when it could not verify the release (e.g. a
        # tree drain timed out on an orphaned engine child) and keeps the model tracked. That
        # is not "unloaded", so the result is carried into the note instead of being dropped.
        unload_ok = None
        if capable and not advisor_will_run:
            from agent_cascade.state_ops import save_instance_state
            # Lock around the save to match ExecutionEngine.save_before_slot_yield: makes the
            # read of _last_endpoint_config + write of _state_label atomic against a concurrent
            # advisor (removes a torn-state window). Safe because the instance's own _state_lock
            # is an RLock and save_instance_state re-acquires it.
            with instance._state_lock:
                saved = bool(save_instance_state(instance, bypass_cooldown=True))  # BEFORE the guard

        def _release_model():
            # First statement inside the try in ShellMixin.execute_shell_command → its
            # exceptions hit that method's except, and this method's own finally still
            # restores.
            nonlocal freed, resident_pre_unload, resident_before, watch_t0, unload_ok
            freed = True  # set BEFORE the POST (media_gen V2/F1 discipline)
            from agent_cascade.state_ops import probe_resident_models, unload_all_models
            # BUG_0161 baseline: what is safe mode about to free? Only these models (plus the
            # caller's own) coming back means a concurrent session took the cards; a model that
            # was not resident here appeared because of the command itself.
            resident_pre_unload = probe_resident_models(ep['api_base'])
            # Until the autoloader says otherwise the release did NOT happen: an exception
            # here must not leave `unload_ok` at its "never attempted" None.
            unload_ok = False
            unload_ok = unload_all_models(ep['api_base'])
            if not unload_ok:
                logger.warning('[shell_cmd] model not unloaded before command')
            # BUG_0150 baseline: if the cards are still held after a successful 200, the
            # unload was a no-op (pinned model / control-plane miss) and the run is doomed
            # regardless of what happens next. Start the clock AFTER the unload so "elapsed"
            # is command time, not unload time.
            resident_before = probe_resident_models(ep['api_base'])
            watch_t0 = time.monotonic()

        try:
            result = pool.operation_manager.execute_shell_command(
                command=command,
                justification=justification,
                agent_name=agent_name,
                cwd=cwd,
                timeout=timeout,
                execution_mode='safe',
                before_execute=(_release_model if capable else None),
                guard_is_first=guard_is_first,  # batch hints: tell the advisor to skip-save / defer-restore
                guard_is_last=guard_is_last,
                dry_run=dry_run,
            )
        finally:
            # BUG_0150: probe BEFORE the restore below — that restore loads OUR model, which
            # would otherwise be indistinguishable from a concurrent reload.
            if freed:
                from agent_cascade.state_ops import probe_resident_models
                resident_after = probe_resident_models(ep['api_base'])
                elapsed = time.monotonic() - watch_t0 if watch_t0 is not None else None
            try:
                if freed and (saved or advisor_will_run):
                    # Model was released → restore KV to the endpoint we actually hold
                    # (never a stale _last_endpoint_config). Restore by the STABLE label
                    # (instance_name), not the consume-once _state_label: a system agent
                    # (Security/Compressor) may have consumed _state_label inside the
                    # approval window before this unload, but the state FILE it wrote
                    # survives the load, so re-issuing state/load for the stable label
                    # re-warms the KV. Never raises.
                    from agent_cascade.state_ops import restore_held_slot_state, kv_save_label
                    restored = bool(restore_held_slot_state(pool, instance, agent_name,
                                                            label=kv_save_label(instance)))
                elif freed:
                    # The tool's own save FAILED or timed out, and no advisor owns the
                    # label — there is nothing fresh to restore. Loading would apply an
                    # arbitrarily old snapshot and report success against a stale snapshot. The unload still
                    # happened: RAM was the trigger, and memory safety wins over KV
                    # preservation. The KV is cold from here on; the next turn reprocesses.
                    logger.warning('[shell_cmd] safe mode: state save failed — skipping the '
                                   'post-command KV restore (no fresh snapshot to load)')
                elif saved:
                    # We saved but never unloaded (e.g. rejected): clear the label we set so
                    # it can't re-fire an expensive load; the KV is still warm.
                    from agent_cascade.state_ops import clear_orphaned_state_label
                    clear_orphaned_state_label(instance, agent_name)
            finally:
                # Always release the safe-mode KV override, even if the restore raised.
                if instance is not None:
                    with instance._state_lock:
                        instance._safe_mode_kv = False

        # Everything after the entry anchor is the cost the agent pays: save + approval gate +
        # unload + probes + command + KV restore. Measured AFTER the restore so the KV re-warm is
        # included — that is the expensive half, and it was measured nowhere before. Side-effect
        # free, so it runs on every path (the WARNING heads want the duration too).
        total_s = time.monotonic() - safe_t0
        if freed and isinstance(ep, dict):
            # Free RAM AFTER the restore = the state the next command will face. Same cheap,
            # server-cached /v1/status body the residency probes already use (all hit
            # `ep['api_base']`); best-effort. Gated on `freed`: a rejected or degraded command
            # unloaded nothing, so there is no tax to advise about and no extra GET to spend.
            # The isinstance(ep, dict) gate is load-bearing — ep is None/non-dict on the
            # non-capable path, where the bare ep['api_base'] below would raise TypeError.
            from agent_cascade.state_ops import ram_vram_pressure
            settings = getattr(pool, 'settings', None)
            ram_floor = (getattr(settings, 'safe_mode_auto_ram_floor_mb', SAFE_MODE_AUTO_RAM_FLOOR_MB)
                         if settings is not None else SAFE_MODE_AUTO_RAM_FLOOR_MB)
            vram_floor = (getattr(settings, 'safe_mode_auto_vram_floor_mb', SAFE_MODE_AUTO_VRAM_FLOOR_MB)
                          if settings is not None else SAFE_MODE_AUTO_VRAM_FLOOR_MB)
            ram_free_mb = ram_vram_pressure(ep['api_base'], ram_floor, vram_floor)['ram_free_mb']

        # ── Notification: gated on `freed` alone, but HONEST about what happened. ──
        # Never emitted on REJECTED/ERROR/degraded results, since freed is only ever
        # set inside before_execute, which is unreachable on the rejection path. The KV
        # half of the note is driven by what actually ran: the restore is skipped when the
        # save failed and may itself fail, so claiming "KV state restored" unconditionally
        # made the tool output contradict the autoloader log in both incident reports.
        # BUG_0150: the model half is now VERIFIED, not assumed — a concurrent session can
        # reload the model mid-command, and a "successfully" run under memory starvation
        # silently skips rows. Say so instead of implying a guarantee that never existed.
        note = ''
        if freed:
            # BUG_0161: pass the pre-unload set + the caller's own model so a load the command
            # itself triggered is not misreported as a concurrent session.
            owner_model = ep.get('model') if isinstance(ep, dict) else None
            violation_kind, violation_text = _safe_mode_violation(
                resident_before, resident_after, elapsed,
                unloaded_models=resident_pre_unload, owner_model=owner_model)
            unload_failed = unload_ok is False
            dur = f'{total_s:.1f}s' if total_s is not None else 'unknown'
            if violation_kind is None:
                free_for = (f' for the whole command window ({elapsed:.1f}s)'
                            if isinstance(elapsed, (int, float)) else '')
                head = (f'[safe] Local model(s) unloaded before the command were verified free'
                        f'{free_for}. Safe mode cost {dur} total (save + unload + command + KV restore)')
            elif violation_kind == 'unknown' and unload_failed:
                # BUG_0152: the POST failed AND nothing can confirm the release. The old wording
                # ("unloaded before the command") was an outright false claim here — this is the
                # 2026-10-25 shape: a 500 tree-drain timeout, the model still tracked, and the
                # loader free to reload it mid-command.
                head = ('[safe] WARNING: the pre-command unload FAILED and this endpoint cannot '
                        f'report what is resident; safe mode cost {dur} total '
                        '(save + unload + command + KV restore)')
                violation_kind = 'unload_failed'
                violation_text = ('the autoloader did not confirm the release, so the model may have '
                                  'stayed loaded while the command ran. Any result that needed free '
                                  'VRAM/RAM is VOID; re-run with the cards free.')
            else:
                head = (f'[safe] Local model(s) unloaded before the command; safe mode cost {dur} '
                        'total (save + unload + command + KV restore)')
                if unload_failed and violation_text:
                    violation_text += ' (the pre-command unload request itself failed)'
            # BUG_0161: "a model appeared" is not by itself a broken guarantee. Only a freed
            # model coming back voids the run; a self-load is a NOTE, not a WARNING.
            informational = violation_kind in ('self_loaded', 'unattributed_load', 'command_loaded')
            if restored:
                tail = 'KV state restored after.'
            elif saved or advisor_will_run:
                # The restore ran but did not succeed (or was skipped because the held
                # endpoint moved) — the KV is cold and the next turn reprocesses.
                tail = 'KV state could NOT be restored (the conversation will be reprocessed).'
            else:
                tail = 'KV state save failed, no restore attempted (the conversation will be reprocessed).'
            note = f'{head}; {tail}\n'
            if isinstance(ram_free_mb, (int, float)) and ram_free_mb < ram_floor:
                note += ('[safe] Free system RAM is low ('
                         f'{ram_free_mb:.0f} MB). Prefer read_file/grep/code_interpreter over '
                         'shell_cmd: every safe-mode command pays this extra unload/re-warm time, '
                         'and low RAM keeps forcing it.\n')
            if violation_text:
                if informational:
                    note += f'[safe] NOTE: {violation_text}\n'
                    logger.info('[shell_cmd] safe-mode residency note (%s): %s',
                                violation_kind, violation_text)
                else:
                    note += f'[safe] WARNING: {violation_text}\n'
                    logger.warning('[shell_cmd] safe-mode guarantee broken (%s): %s',
                                   violation_kind, violation_text)
        if note:
            # Canonical notification channel — drained as a trailing <system-notification> block
            # by CompressionHandler._assemble_tool_result (Step 5), so it is appended after the
            # body and can never be cut by the 2000-char shell truncation. Never pre-pended to the
            # command output: it is metadata about the tool call, not part of it.
            # `note` is built with a trailing '\n' per line; _drain_tool_warnings joins entries with
            # '\n\n', so those newlines would render as blank lines inside the block. Drop the empty
            # ones so the queue entry is exactly one line per part (head+tail, advice, violation).
            _lines = [ln for ln in note.splitlines() if ln.strip()]
            if _lines:
                from agent_cascade.operation_manager import _queue_tool_warning
                _queue_tool_warning(pool, agent_name, '\n'.join(_lines))
        return result


def _advertise_dry_run_params() -> None:
    """BUG_0425: add the optional ``dry_run`` boolean to the shell_cmd schema.

    Reads the live ``settings.TOOL_DRY_RUN_ENABLED`` handle (monkeypatchable). Kept as a
    function so a test can flip the flag and re-apply without reloading the module. The
    property is never added when the flag is off, so the default schema is unchanged and
    the default metadata-invariant test passes with NO dna.py edit.
    """
    if not _ac_settings.TOOL_DRY_RUN_ENABLED:
        return
    ShellCmd.parameters['properties']['dry_run'] = {'type': 'boolean', 'description': _DRY_RUN_DESC}


_advertise_dry_run_params()
