"""Extensible slash-command dispatcher for the Telegram bridge (Phase 2).

Registered system commands are intercepted by ``bot.on_message`` BEFORE any agent
injection, dispatched through the ``COMMANDS`` registry below, and answered
directly. They NEVER reach the AC agent and are never logged as agent messages —
the only path into AC from this module is the thin ``ACClient`` REST methods
(stop/restart/...), never ``inject_message``.

Unregistered ``/...`` commands (e.g. ``/compress x``) are NOT rejected here: they
fall through (dispatch returns None) so ``bot.on_message`` forwards them to the AC
agent via ``inject_message`` — AC-side slash commands keep working from Telegram.

Design for easy expansion: adding a command = one ``CommandHandler`` entry in
``COMMANDS``. No if/elif chains anywhere; /help is generated from the registry, so
new commands appear automatically.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from agent_cascade import settings
from agent_cascade.log import logger

from .ac_client import ACClient, ACError
from .config import BridgeConfig


@dataclass
class CommandContext:
    """Everything a command handler needs to do its job."""

    ac: ACClient
    cfg: BridgeConfig
    args: str = ''  # raw text after the command word (may be empty)


@dataclass
class CommandHandler:
    """One slash-command: name, /help description, and an async run()."""

    name: str
    description: str
    run: Any  # async callable(CommandContext) -> str; kept untyped to avoid import cycles

    async def __call__(self, ctx: CommandContext) -> str:
        return await self.run(ctx)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def _cmd_new(ctx: CommandContext) -> str:
    await ctx.ac.reset()
    return '🆕 New session started'


def _approval_label(approval: Dict[str, Any]) -> str:
    """Short human label for a pending approval: '<tool> (<request_id>)'."""
    tool = approval.get('tool_name') or 'tool'
    rid = approval.get('request_id') or '?'
    return f'{tool} ({rid})'


# State emoji per AgentState.name — keep short for mobile width.
_TG_STATE_ICONS = {
    'RUNNING': '\U0001F3A2',   # 🎢 actively working
    'SLEEPING': '\u23F8',      # ⏸️  waiting on async tool
    'COMPLETING': '\u2705',    # ✅ wrapping up
}


def _fmt_usage(n: int | None) -> str:
    """Compact human token/word count: 999 -> '999', 12400 -> '12.4k', 1_200_000 -> '1.2M'."""
    if n is None:
        return ''
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k"
    return f"{n / 1_000_000:.1f}M"


def _active_inst_line(inst: dict) -> str:
    """One compact line per active agent: icon, name, [turn/max], ~tokens."""
    name = inst.get('name') or inst.get('agent_class') or '?'
    icon = _TG_STATE_ICONS.get(inst.get('state'), '•')
    turns = inst.get('max_turns')
    turn_txt = f"  [{inst.get('turn', 0)}/{turns}]" if turns else ''
    tok = _fmt_usage(inst.get('tokens'))
    return f"  • {icon} {name}{turn_txt}  ~{tok}tok" if tok else f"  • {icon} {name}{turn_txt}"


def _find_pending(status: Dict[str, Any], arg: str) -> Optional[Dict[str, Any]]:
    """Pick the pending approval to act on.

    With an arg: exact match on request_id, else substring match on request_id /
    tool_name (first hit). Without an arg: the first pending approval.
    """
    pending = status.get('pending_approvals') or []
    if not pending:
        return None
    if not arg:
        return pending[0]
    for a in pending:
        if str(a.get('request_id', '')) == arg:
            return a
    for a in pending:
        hay = f"{a.get('request_id', '')} {a.get('tool_name', '')}"
        if arg.lower() in hay.lower():
            return a
    return None


async def _cmd_status(ctx: CommandContext) -> str:
    token, _secret = await ctx.ac.ensure_token()
    status = await ctx.ac.get_status(token)
    lines: List[str] = []
    if status.get('generating'):
        lines.append(f"🏃 Generating (active agent: {status.get('active_agent') or '?'})")
    else:
        lines.append('💤 Idle (not generating)')

    # ── Non-idle agents with turns + context usage ────────────────────────────
    instances = status.get('active_instances') or []
    if instances:
        lines.append(f"🤖 Active agents ({len(instances)}):")
        shown = instances[:8]                       # mobile width budget
        for inst in shown:
            lines.append(_active_inst_line(inst))
        if len(instances) > 8:
            lines.append(f'  … and {len(instances) - 8} more')
    else:
        lines.append('🤖 No active agents')

    pending = status.get('pending_approvals') or []
    if pending:
        lines.append(f'⏳ Pending approvals ({len(pending)}):')
        for a in pending[:10]:
            lines.append(f"  • {_approval_label(a)}")
        if len(pending) > 10:
            lines.append(f'  … and {len(pending) - 10} more')
    else:
        lines.append('⏳ No pending approvals')
    return '\n'.join(lines)


async def _cmd_yes(ctx: CommandContext) -> str:
    token, _secret = await ctx.ac.ensure_token()
    status = await ctx.ac.get_status(token)
    approval = _find_pending(status, ctx.args.strip())
    if approval is None:
        return 'Nothing pending to approve.'
    result = await ctx.ac.approve(approval['request_id'])
    outcome = result.get('result', '') if isinstance(result, dict) else ''
    if isinstance(outcome, str) and outcome.startswith('ERROR'):
        # "already resolved" is a benign no-op (race with UI or a double /yes).
        logger.info('/yes: %s', outcome)
        return '✅ Already resolved.'
    return f"✅ Approved {_approval_label(approval)}"


async def _cmd_no(ctx: CommandContext) -> str:
    token, _secret = await ctx.ac.ensure_token()
    status = await ctx.ac.get_status(token)
    approval = _find_pending(status, ctx.args.strip())
    if approval is None:
        return 'Nothing pending to reject.'
    result = await ctx.ac.reject(approval['request_id'])
    outcome = result.get('result', '') if isinstance(result, dict) else ''
    if isinstance(outcome, str) and outcome.startswith('ERROR'):
        logger.info('/no: %s', outcome)
        return '❌ Already resolved.'
    return f"❌ Rejected {_approval_label(approval)}"


async def _cmd_stop(ctx: CommandContext) -> str:
    await ctx.ac.stop()
    return '🛑 Stopped the current agent'


async def _cmd_restart(ctx: CommandContext) -> str:
    await ctx.ac.restart()
    return '🔄 Restarting AC server…'


def _build_help_text() -> str:
    lines = ['Available commands:']
    for cmd in COMMANDS.values():
        lines.append(f"/{cmd.name} — {cmd.description}")
    return '\n'.join(lines)


async def _cmd_help(ctx: CommandContext) -> str:
    return _build_help_text()


def _parse_on_off(arg: str) -> Optional[bool]:
    a = (arg or '').strip().lower()
    if a in ('on', '1', 'true', 'yes'):
        return True
    if a in ('off', '0', 'false', 'no'):
        return False
    return None


def _afk_on_off_reply(on: bool) -> str:
    """The on/off reply, shared by the bare-toggle and explicit on/off paths."""
    if on:
        return ('🌙 AFK on — pending approvals auto-rejected, '
                'and an auto-reply nudge is sent when the agent goes idle.')
    return '🌙 AFK off — approvals wait for you, no idle nudges.'


async def _cmd_afk(ctx: CommandContext) -> str:
    parts = ctx.args.split()
    if not parts:
        # Bare /afk toggles the on/off state; no mode is sent, so the stored mode
        # is preserved (read the live flag, flip it).
        state = await ctx.ac.get_state()
        current = bool((state.get('pool_settings') or {}).get('afk_enabled', False))
        result = await ctx.ac.set_afk(not current)
        on = bool((result or {}).get('enabled', not current))
        return _afk_on_off_reply(on)
    arg = parts[0].strip().lower()
    # Any extra token (e.g. a legacy '/afk on 300') is ignored — the time-based approval
    # timeout is a separate feature configured in the UI, not via this command.
    if arg in ('basic', 'admin'):
        # basic/admin enable AFK AND set the idle-nudge mode in one call.
        result = await ctx.ac.set_afk(True, mode=arg)
        mode = (result or {}).get('mode', arg)
        if mode == 'admin':
            return ('🌙 AFK on (admin mode) — the Admin agent reviews idle sessions; '
                    'pending approvals auto-rejected.')
        return ('🌙 AFK on (basic mode) — a plain auto-reply nudge is sent '
                'when the agent goes idle.')
    enabled = _parse_on_off(arg)
    if enabled is None:
        return 'Usage: /afk on|off|basic|admin'
    result = await ctx.ac.set_afk(enabled)
    on = bool((result or {}).get('enabled', enabled))
    return _afk_on_off_reply(on)


async def _cmd_security(ctx: CommandContext) -> str:
    enabled = _parse_on_off(ctx.args)
    if enabled is None:
        return 'Usage: /security on|off'
    await ctx.ac.set_auto_security(enabled)
    return '🔒 Auto-security ON' if enabled else '🔓 Auto-security OFF'


# Reply label map. Format follows web_ui/app.js renderEffortInfo (turn/sub/budgeting),
# but full words ('Medium') rather than the sidebar's abbreviated 'Med' — readability only,
# deliberately NOT byte-identical to the sidebar.
_EFFORT_LABEL = {'low': 'Low', 'medium': 'Medium', 'high': 'High', 'ultra': 'Ultra'}


def _effort_reply(notch: str, turn_caps: Dict[str, Any], nested_caps: Dict[str, Any]) -> str:
    """Render 'Effort → High (100 turns · 7 sub · budgeting on)'.

    Budgeting on/off is intrinsic to the notch and matches the Web UI renderer
    (web_ui/app.js:475 — ultra forces budgeting OFF, else ON). The caps are passed in
    from the live server snapshot so the reply tracks a settings.py tweak; the caller
    resolves them (snapshot first, module defaults as fallback).
    """
    turn = turn_caps.get(notch)
    parts = ['no cap' if turn is None else f'{turn} turns']
    nested = nested_caps.get(notch)
    if nested is not None:
        parts.append(f'{nested} sub')
    parts.append('budgeting off' if notch == 'ultra' else 'budgeting on')
    return f"✅ Effort → {_EFFORT_LABEL.get(notch, notch)} ({' · '.join(parts)})"


async def _cmd_effort(ctx: CommandContext) -> str:
    parts = ctx.args.split()
    if not parts:
        # bare /effort → report current level + caps from the live server snapshot
        ps = (await ctx.ac.get_state() or {}).get('pool_settings') or {}
        notch = settings.normalize_effort_level(ps.get('effort_level'))
        tc = ps.get('effort_turn_caps', dict(settings.EFFORT_TURN_CAPS))
        nc = ps.get('effort_nested_caps', dict(settings.EFFORT_NESTED_CAPS))
        return f"ℹ️ {_effort_reply(notch, tc, nc)}"
    notch = parts[0].strip().lower()
    if notch not in settings.EFFORT_LEVELS:               # reject gate: exact notch set (not normalize)
        return 'Usage: /effort low|medium|high|ultra'
    result = await ctx.ac.set_effort(notch)
    # applied/rejected are keyed by the REGISTRY KEY 'effort_level', not the notch
    # (apply_settings_changes returns {key: value}; keying on the notch would always read rejected).
    applied = (result or {}).get('applied') or {}
    if 'effort_level' not in applied:
        rej = ((result or {}).get('rejected') or {}).get('effort_level')
        return f"⚠️ /effort rejected: {rej or 'server did not apply the change'}"
    # Same server snapshot is the source of truth for caps; read it once.
    ps = (await ctx.ac.get_state() or {}).get('pool_settings') or {}
    tc = ps.get('effort_turn_caps', dict(settings.EFFORT_TURN_CAPS))
    nc = ps.get('effort_nested_caps', dict(settings.EFFORT_NESTED_CAPS))
    return _effort_reply(notch, tc, nc)


async def _cmd_restore(ctx: CommandContext) -> str:
    name = ctx.args.strip()
    if not name:
        return 'Usage: /restore <session-name>'
    await ctx.ac.restore_session(name)
    return f"📂 Restored session '{name}'"


def _kv_reply(result: Dict[str, Any]) -> str:
    """Surface the server's structured kv_state ``message`` verbatim.

    The REST/WS core (``do_save_kv``/``do_load_kv``) already words every outcome —
    success, ``not_capable``, ``busy``, ``save_failed`` — so Telegram adds no
    capability UI of its own, just an icon prefix.
    """
    msg = result.get('message') if isinstance(result, dict) else None
    return msg or 'no result message returned'


async def _cmd_savekv(ctx: CommandContext) -> str:
    """Save KV state: /savekv [instance-name] (omitted = current session instance)."""
    result = await ctx.ac.save_kv(ctx.args.strip() or None)
    return f'💾 {_kv_reply(result)}'


async def _cmd_loadkv(ctx: CommandContext) -> str:
    """Load saved KV state: /loadkv [instance-name] (omitted = current session instance)."""
    result = await ctx.ac.load_kv(ctx.args.strip() or None)
    return f'📥 {_kv_reply(result)}'


def _stacks_msg(result: Dict[str, Any]) -> str:
    """Surface a stack-operation ``message`` verbatim, falling back to status."""
    if isinstance(result, dict):
        msg = result.get('message')
        if msg:
            return msg
        status = result.get('status')
        if status:
            return f'ok' if status == 'ok' else f'failed: {status}'
    return 'no result message returned'


def _render_stacks(result: Dict[str, Any]) -> str:
    """Render the GET /api/stacks payload as a compact Telegram list."""
    if not isinstance(result, dict):
        return '🗂️ no result from AC'
    active = result.get('active_stack_id')
    stacks = result.get('stacks') or {}
    if not stacks:
        return '🗂️ no stacks registered (swap disabled or nothing parked)'
    lines = ['🗂️ stacks:']
    for sid, snaps in stacks.items():
        marker = ' *active' if sid == active else ''
        lines.append(f'  {sid}{marker}: {len(snaps)} snapshot(s)')
    return '\n'.join(lines)


async def _cmd_snapshot(ctx: CommandContext) -> str:
    """Capture a fleet snapshot: /snapshot [stack-id] (omitted = current active stack)."""
    if not settings.ENABLE_STACK_SWAP:
        return '📸 stack swap disabled (set ENABLE_STACK_SWAP=true)'
    stack_id = ctx.args.strip() or None
    if not stack_id:
        active = (await ctx.ac.list_stacks()).get('active_stack_id')
        if not active:
            return '📸 no active stack to snapshot (swap disabled?)'
        stack_id = active
    result = await ctx.ac.snapshot_stack(stack_id)
    if isinstance(result, dict) and result.get('snapshot_id'):
        return f"📸 snapshotted stack '{result['stack_id']}' (snapshot {result['snapshot_id']})"
    return f'📸 {_stacks_msg(result)}'


async def _cmd_stack(ctx: CommandContext) -> str:
    """Fleet stacks: /stack list | /stack swap <stack-id>."""
    if not settings.ENABLE_STACK_SWAP:
        return '🗂️ stack swap disabled (set ENABLE_STACK_SWAP=true)'
    parts = ctx.args.split()
    sub = parts[0].lower() if parts else 'list'
    if sub == 'list':
        return _render_stacks(await ctx.ac.list_stacks())
    if sub == 'swap':
        if len(parts) < 2:
            return '⚠️ usage: /stack swap <stack-id>'
        return f'🔄 {_stacks_msg(await ctx.ac.swap_stack(parts[1]))}'
    return '⚠️ usage: /stack [list | swap <stack-id>]'


#: Usage line for /quick; the optional leading effort notch is documented here.
_QUICK_USAGE = '⚠️ usage: /quick [low|medium|high|ultra] <text>'


def _quick_error_msg(exc: ACError) -> str:
    """Map a job-trigger ``ACError`` to a user-friendly /quick failure reply.

    The server is the source of truth on swap-enable and job existence, so the
    distinction lives in its HTTP status (carried on ``ACError.status_code``):
    404 unknown/disabled job, 503 job stack full, 501 swap disabled. Anything
    else (or a status-less failure, e.g. a connection drop) falls back to the
    generic error text so the user still sees what went wrong.
    """
    code = getattr(exc, 'status_code', None)
    if code == 404:
        return "⚠️ Job 'quick' not found"
    if code == 503:
        return '⚠️ Job stack is full, try again later'
    if code == 501:
        return '⚠️ Stack swap is disabled in settings'
    return f'⚠️ /quick failed: {exc}'


async def _cmd_quick(ctx: CommandContext) -> str:
    """Queue a quick event job: /quick [low|medium|high|ultra] <text> (BUG_0377).

    Fire-and-forget. Triggering ``quick`` parks the live interactive session,
    runs ``<text>`` once on a throwaway job stack, then restores the session with
    its conversation intact. We only stack the trigger here — the run happens on
    the pool's serial worker thread — so the reply is immediate and never blocks
    the bot. We do not short-circuit on ``settings.ENABLE_STACK_SWAP`` locally:
    the AC server owns the swap flag, so a swap-off server answers 501 and we
    surface that as a friendly reply rather than trusting a possibly-stale local
    copy of the setting.

    An optional leading effort notch forces the job's run to that notch, overriding
    the job's configured effort. Without it the trigger carries no override and the
    job runs at its own default. A single-word message (e.g. "/quick low") is treated
    as the text, not as an effort — the notch only applies when text follows it.
    """
    raw = ctx.args.strip()
    if not raw:
        return _QUICK_USAGE
    parts = raw.split(maxsplit=1)
    effort = None
    if len(parts) == 2 and parts[0].strip().lower() in settings.EFFORT_LEVELS:
        effort = parts[0].strip().lower()
        text = parts[1].strip()
    else:
        text = raw
    try:
        await ctx.ac.trigger_job('quick', {'text': text}, effort=effort)
    except ACError as exc:
        logger.warning('/quick trigger failed (status=%s): %s',
                       getattr(exc, 'status_code', None), exc)
        return _quick_error_msg(exc)
    return '✅ Quick job queued'


# ---------------------------------------------------------------------------
# Registry — adding a command is one entry here.
# ---------------------------------------------------------------------------

COMMANDS: Dict[str, CommandHandler] = {
    c.name: c for c in [
        CommandHandler('new', 'Start a fresh AC session (reset)', _cmd_new),
        CommandHandler('status', 'Show generating state and pending approvals', _cmd_status),
        CommandHandler('yes', 'Approve the first (or named) pending approval', _cmd_yes),
        CommandHandler('no', 'Reject the first (or named) pending approval', _cmd_no),
        CommandHandler('stop', 'Stop the current agent', _cmd_stop),
        CommandHandler('restart', 'Restart the AC server', _cmd_restart),
        CommandHandler('afk', 'Toggle AFK (auto-reject approvals + idle auto-reply): /afk on|off|basic|admin', _cmd_afk),
        CommandHandler('security', 'Toggle auto-ask security: /security on|off', _cmd_security),
        CommandHandler('restore', 'Restore a saved session: /restore <name>', _cmd_restore),
        CommandHandler('savekv', 'Save KV state of an agent: /savekv [instance-name]', _cmd_savekv),
        CommandHandler('loadkv', 'Load saved KV state: /loadkv [instance-name]', _cmd_loadkv),
        CommandHandler('snapshot', 'Capture a fleet snapshot: /snapshot [stack-id]', _cmd_snapshot),
        CommandHandler('stack', 'Fleet stacks: /stack list | /stack swap <stack-id>', _cmd_stack),
        CommandHandler('quick', 'Queue a quick job: /quick [low|medium|high|ultra] <text>', _cmd_quick),
        CommandHandler('effort', 'Show/set effort notch: /effort [low|medium|high|ultra]', _cmd_effort),
        CommandHandler('help', 'List all commands (alias: /?)', _cmd_help),
    ]
}

# Aliases: bare '?' is the help command.
_ALIASES: Dict[str, str] = {'?': 'help'}


def parse_command(text: str) -> Optional[Tuple[str, str]]:
    """Parse ``/name arg1 arg2`` into ``(command_name, args)``.

    Returns None for non-command text (anything not starting with '/').
    Aliases are resolved ('/?' -> 'help'). Case-insensitive command names.
    """
    if not text or not text.startswith('/'):
        return None
    body = text[1:]
    # Telegram may append a bot mention for group chats: /cmd@botname — strip it.
    word, _, rest = body.partition(' ')
    name = word.split('@', 1)[0].lower()
    name = _ALIASES.get(name, name)
    return name, rest.strip()


async def dispatch_command(text: str, ac: ACClient, cfg: BridgeConfig) -> Optional[str]:
    """Handle one message if it is a registered command.

    Returns the reply text to send to Telegram, or None when the caller should
    fall through to the normal inject-and-wait flow — both for non-command text
    and for UNREGISTERED ``/...`` commands (forwarded to the agent so AC-side
    slash commands like /compress x reach it). Registered commands are intercepted
    and answered directly. AC errors are converted to short human-readable failure
    replies — this function never raises and never touches ``ac.inject_message``.
    """
    parsed = parse_command(text)
    if parsed is None:
        return None
    name, args = parsed
    cmd = COMMANDS.get(name)
    if cmd is None:
        # Unregistered slash command: forward to the agent (fall through). This lets
        # AC-side slash commands like /compress x reach the agent instead of being
        # rejected here. Returns None so bot.on_message proceeds to inject_message.
        logger.info('Unregistered command /%s forwarded to agent', name)
        return None

    ctx = CommandContext(ac=ac, cfg=cfg, args=args)
    try:
        reply = await cmd(ctx)
    except ACError as e:
        logger.error('command /%s failed: %s', name, e)
        return f"⚠️ /{name} failed: {e}"
    except Exception as e:  # noqa: BLE001 - a handler bug must not kill the bot
        logger.exception('command /%s raised unexpectedly', name)
        return f'⚠️ /{name} hit an unexpected error.'
    logger.info('command /%s handled (args=%r)', name, args[:80])
    return reply
