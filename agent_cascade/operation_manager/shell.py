"""Shell execution — safety check and command execution mixin."""

import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

# Project imports (used by ShellMixin.execute_shell_command)
from agent_cascade.log import logger
from agent_cascade.settings import SHELL_STOP_POLL_INTERVAL
from agent_cascade.shell_utils import (DRAIN_THREAD_JOIN_TIMEOUT, build_protected_kill_pids, build_shell_env,
                                       configure_windows_utf8, drain_pipe_chunks, git_autogc_hint_for_output,
                                       killable_descendants_by_creation_time)
from agent_cascade.tool_utils import truncate_with_spillover

# ─── Named constants (avoid magic numbers) ──────────────────────────────
TASKKILL_RETRY_DELAY = 0.5  # Seconds between taskkill passes on timeout
MAX_PROCESS_TREE_DEPTH = 10  # Max recursion depth when killing process descendants
DEFAULT_SHELL_TIMEOUT = 30  # Default seconds before shell command times out
MAX_SHELL_TIMEOUT = 3600  # Maximum allowed shell command timeout (1 hour)

# Platform flag (evaluated once at import time)
ON_WINDOWS = os.name == 'nt'

# Windows `cd /d <path>` drive-change switch. The switch is not part of the target:
# leaving it in makes the cd-containment resolver treat "/d N:\..." as a relative
# path, so a read-only command is denied auto-approval and (for a system agent)
# falls into the human approval gate, which has no human → deadlock.
_CD_WINDOWS_FLAG_RE = re.compile(r'^/d\s*', re.IGNORECASE)

# Rejection for a strict read-only command whose cd target resolves outside the
# allowed roots. Restricted (system-invoked) agents have no human in the loop, so
# this is REJECTED instead of prompted — distinct from the unsafe-command message
# so the agent can correct the path rather than switch tools.
RESTRICTED_OUTSIDE_MSG = ('REJECTED: Command not allowed for system agents. The command '
                          '(or its cd target) resolves outside the permitted folders. '
                          'Use __help to see allowed commands.')

# Matches a Python launcher (python / python3 / py) followed by a -c or -e flag.
# Used by ShellMixin._detect_multiline_python (BUG_0012); the argument itself is
# scanned separately with quote-state tracking so inner quotes don't hide newlines.
# The token boundary excludes .exe-suffixed / versioned forms (e.g. python.exe,
# python3.11) — same accepted "path-qualified invocation" limitation class as
# ShellCmd._split_command_stages (a bare `py` after a path separator still matches).
_PYTHON_C_FLAG_RE = re.compile(r'\b(?:python[23]?|py)(?:\s+-\w+)*\s+-[ce]\s+', re.IGNORECASE)

# ─── Module-level helper (used inside ShellMixin) ──────────────────────


def _run_taskkill(pid: int, timeout: int = 10, tree: bool = False) -> subprocess.CompletedProcess:
    """Run taskkill to forcibly terminate a Windows process by PID.

    Args:
        pid: Process ID to kill.
        timeout: Seconds before the taskkill call itself times out.
        tree: Also kill descendants (``/T``). Used for the first pass on a known
            shell root so cmd.exe children die with it. Leaf PIDs discovered by
            the WMIC sweep must be killed WITHOUT ``/T`` — a leaf that has been
            adopted/reparented could otherwise take unrelated processes with it.

    Returns:
        subprocess.CompletedProcess on success.

    Raises:
        Exception if taskkill fails or times out.
    """
    args = ['taskkill', '/F']
    if tree:
        args.append('/T')
    args.extend(['/PID', str(pid)])
    logger.debug(f"[ProcessKill] shell: taskkill {'/F /T' if tree else '/F'} pid={pid}")
    return subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
        encoding='utf-8',
        errors='replace',
    )


def _get_parent_pid_windows(pid: int) -> Optional[int]:
    """Parent PID of ``pid`` via WMIC, or None when the lookup yields nothing.

    Best-effort by design: ``wmic`` is a deprecated Windows 11 dependency and the
    process may already be gone, so callers treat None as "chain ends here". The
    only consumer is the never-kill protected set in
    ``ShellMixin._terminate_process_tree_windows``.
    """
    try:
        res = subprocess.run(
            ['wmic', 'process', 'where', f'ProcessId={pid}', 'get', 'ParentProcessId'],
            capture_output=True,
            text=True,
            timeout=5,
            encoding='utf-8',
            errors='replace',
        )
    except Exception as e:
        logger.debug(f"[ProcessKill] Parent-PID query for pid={pid} failed (non-critical): {e}")
        return None
    for line in res.stdout.strip().split('\n'):
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def _sync_shell_superseded(pool, generation) -> bool:
    """True when a running sync shell_cmd should be cancelled.

    Covers the two ways a call is abandoned while it blocks in ``proc.wait()``:

    * the user pressed Stop — ``AgentPool.stopped`` is set by ``stop_session()``;
    * a newer run generation started (Stop + new turn, reset, session load) —
      ``pool._run_generation`` no longer matches the value captured at launch.

    Strict on purpose, like ``api_router_pkg.helpers._stop_requested``: pool
    doubles (MagicMock) expose truthy auto-attributes, so only a real ``True``
    flag or a real int generation mismatch counts. Safe with pool=None.
    """
    if getattr(pool, 'stopped', False) is True:
        return True
    current = getattr(pool, '_run_generation', None)
    return isinstance(current, int) and isinstance(generation, int) and current != generation


def _head_of_chunks(chunks: List[str], limit: int) -> str:
    """BUG_0603: first `limit` characters of a chunk list WITHOUT joining it whole.

    The failure diagnostic runs inside the except handler of a failure that is very
    plausibly a MemoryError from `''.join(stdout_chunks)` on a multi-GB stream, so
    repeating that join there would re-raise the same OOM *inside* the handler and
    escape `execute_shell_command` with no result at all. Accumulate just enough
    chunks to cover `limit` instead.
    """
    parts: List[str] = []
    size = 0
    for chunk in chunks:
        parts.append(chunk)
        size += len(chunk)
        if size >= limit:
            break
    return ''.join(parts)[:limit]


# ─── Mixin: Shell methods for OperationManager ─────────────────────────


class ShellMixin:
    """Shell execution methods. Expects self to have __init__-set attributes."""

    # ------------------------------------------------------------------
    # Safe git sub-commands (read-only, or read-only-only once guarded by
    # _SAFE_GIT_SUBCOMMAND_READONLY_SUBACTIONS below). Mutating-by-default
    # verbs (prune/pack-refs/replace/rerere/notes) are deliberately absent —
    # they have no read-only-only value a reviewer cannot approve manually
    # (BUG_0667). 'stash' remains listed but is gated to its read-only
    # sub-actions (list/show); the default mutating form is never auto-approved.
    # BUG_0669 demoted 'symbolic-ref' (repoints HEAD to an arbitrary ref) and
    # 'hash-object' (with -w writes a loose object into the object DB) off this
    # list entirely: both are ambiguous (read-only query vs. ref/object write)
    # with no read-only-only form worth auto-approving, so every invocation now
    # prompts — the same demote-only rationale as the BUG_0667 prune/notes
    # removals above.
    _SAFE_GIT_SUBCOMMANDS: set = {
        'diff',
        'status',
        'log',
        'show',
        'branch',
        'tag',
        'remote',
        'rev-parse',
        'config',
        'merge-base',
        'describe',
        'ls-files',
        'ls-tree',
        'stash',
        'shortlog',
        'blame',
        'name-rev',
        'cat-file',
        'for-each-ref',
        'var',
        'version',
        'rev-list',
        'reflog',
        'worktree',
        'count-objects',
        'interpret-trailers',
        'verify-commit',
        'verify-tag',
        'verify-pack',
        'show-ref',
    }

    # Git flags to skip before detecting the subcommand
    # (some consume the next token: -c, -C, --git-dir, --work-tree)
    _GIT_FLAGS: set = {'--no-pager', '-c', '-p', '--paginate', '-C', '--git-dir', '--work-tree'}

    # Async shell control commands (used for validation in both shell.py and shell_cmd.py)
    _CONTROL_COMMANDS: tuple = ('__status', '__kill', '__ctrl_c', '__wait')
    _CONTROL_HEARTBEAT_PREFIX: str = '__heartbeat='

    # Dangerous arguments per git subcommand
    _DANGEROUS_GIT_ARGS: dict[str, set[str]] = {
        'stash': {'drop', 'pop', 'apply', 'clear'},
        # BUG_0675: add the remaining value-less mutating branch verb tokens
        # (`--create-reflog`, `-c`/`--copy`, `-C`, `-f`/`--force`, `-t`/`--track`,
        # `--edit-description`). Absent tokens auto-approved behind a read-only
        # listing flag: the BUG_0669 peek (first token) and BUG_0672 positional
        # walk (bare positional only) both skip flag tokens, so only the
        # all-argv deny scan can reject them (BUG_0670). `--set-upstream-to`
        # stays as-is: its short `-u` takes a value, so it is out of value-less
        # scope (the `=`-joined residual is tracked in the BUG_0672 review).
        'branch': {'-c', '-C', '-d', '-D', '-f', '-m', '-M', '-t',
                   '--copy', '--create-reflog', '--delete', '--edit-description',
                   '--force', '--move', '--set-upstream-to', '--track', '--unset-upstream'},
        'tag': {'-d', '-D', '--delete', '-f', '-F', '-a', '-s'},
        'remote': {'set-url', 'add', 'rm', 'rename', 'set-branches', 'set-head'},
        'config': {'--set', '--add', '--unset', '--unset-all', '-e', '--list-all'},
        'worktree': {'add', 'remove', 'checkout', 'prune'},
        # BUG_0671: subsumed by the `--in-p` prefix rule at :1446 (strict superset of
        #   this exact match, same verb gate); kept so `_format_help` lists it as blocked.
        'interpret-trailers': {'--in-place'},
    }

    # Git subcommands whose DEFAULT action mutates the working tree / refs, so
    # they are auto-approved ONLY when followed by an explicitly read-only
    # sub-action (BUG_0667). `git stash` == `git stash push` deletes worktree
    # content; only `git stash list` / `git stash show` are read-only. A bare
    # verb or any other/flag-first token is demoted to manual review. This also
    # closes the first-arg-only weakness for these verbs: `git stash --help drop`
    # sees `--help` (not in the read-only set) and is rejected.
    _SAFE_GIT_SUBCOMMAND_READONLY_SUBACTIONS: dict[str, set[str]] = {
        'stash': {'list', 'show'},
        # BUG_0668: worktree/remote/config — the three allow-listed verbs in this
        # ticket's scope whose DEFAULT action mutates the working tree / .git config.
        # Same deny-by-default pattern as stash —
        # auto-approve only on an explicit read-only token; anything else (bare
        # verb, mutating sub-action, or a flag-first form that hides the verb)
        # prompts. This closes the args[0]-only deny-list gaps that admitted
        # `worktree lock/move/repair` (no deny token), the `remote remove` alias
        # of `rm`, and the positional write `git config --local <k> <v>`.
        # worktree: only `list` (e.g. `list --porcelain`); add/remove/move/lock/
        #   unlock/prune/repair and the bare verb prompt.
        'worktree': {'list'},
        # remote: read-only sub-actions only (`show`, `get-url`). Bare
        #   `git remote` and the mutating set (add/remove/rm/rename/
        #   set-url/set-branches/set-head/update/prune) prompt. The
        #   `-v`/`--verbose` flag forms are not in this set and fail the
        #   next-token peek, so they prompt too — an acceptable demotion
        #   (deny-by-default never grants on a miss).
        'remote': {'show', 'get-url'},
        # config: only explicit read-only query flags. A positional `<key>` or a
        #   bare scope flag (`--local`/`--global`/`--file`) without a `--get`
        #   token is treated as a WRITE (e.g. `config --local core.hooksPath …`)
        #   and prompts, since the default action writes the config file.
        'config': {'--get', '--get-all', '--get-regexp', '--list', '-l'},
        # BUG_0669: branch/tag/reflog — allow-listed verbs whose mutating effect
        # lives in the sub-action or positional argument, never args[0], so the
        # _DANGEROUS_GIT_ARGS deny-list alone never caught the create/wipe forms.
        # Same deny-by-default shape as stash/worktree/remote/config: auto-approve
        # ONLY when the token right after the verb is in the read-only set; a bare
        # verb, mutating sub-action, positional create, or flag-first form that
        # hides the verb all prompt (fail-closed). Residual — a read-only first
        # token followed by a mutating flag further along (e.g. `git branch
        # --format '%(refname)' -D x`) — needs an all-args deny scan; descoped here
        # and tracked as BUG_0670.
        # branch: listing/selection/current-branch display flags only.
        # --show-current prints the checked-out branch name (no mutation);
        # it is a common one-shot query and must not prompt.
        'branch': {'--list', '-l', '--all', '-a', '--contains', '--format',
                   '--show-current'},
        # tag: list/annotation-view/verify flags only.
        'tag': {'-l', '--list', '-n', '-v'},
        # reflog: only the read-only `show` sub-action; bare verb demotes like
        #   stash/worktree (fail-closed, no bare-verb exception).
        'reflog': {'show'},
        # BUG_0671: interpret-trailers — auto-approve ONLY on read-only `--parse`.
        #   `--parse` is an orthogonal FLAG, not a mutually-exclusive sub-action like
        #   the verbs above, so `--parse --in-place <file>` passes the peek yet really
        #   replaces <file> with parsed trailers only (rc=0, verified git 2.54).
        'interpret-trailers': {'--parse'},
    }

    # BUG_0667 defense-in-depth: anchored imperative-refusal phrases. A caller's
    # justification that explicitly refuses the action it accompanies (e.g.
    # "No — cancel; do not stash. Just use git diff HEAD instead.") is a signal
    # the command should NOT auto-approve, even when the command string itself is
    # structurally read-only.
    _REFUSAL_RE: 're.Pattern[str]' = re.compile(
        r'\bdo\s+not\b'
        r"|don'?t\b"
        r'|\bshould\s+not\b'
        r'|\bnever\b'
        r'|\bcancel\b'
        r'|\babort\b'
        r'|\bwithout\s+(?:running|executing|stashing|doing)\b'
        r'|\binstead\s+(?:of|use|using)\b'
        r'|\brather\s+than\b'
        # Leading "No —" / "No -" refusal: require whitespace on both sides of the
        # dash so harmless hyphenated words like "no-op" do not trigger a demotion.
        r'|\bno\s+[—–-]\s*\S',
        re.IGNORECASE,
    )

    # Safe pipe/filter commands for pipelines (e.g. git diff | grep 'changed')
    _SAFE_PIPE_COMMANDS: set = {
        'grep',
        'egrep',
        'fgrep',
        'head',
        'tail',
        'sort',
        'uniq',
        'wc',
        'cat',
        'more',
        'less',
        'cut',
        'tr',
        'comm',
        'diff',
        'nl',
        'rev',
        'fold',
        'findstr',
    }

    # Safe primary commands (directory listing / file inspection)
    _SAFE_PRIMARY_COMMANDS: set = {
        'find',
        'dir',
        'ls',
        'tree',
        'directory',
        'vfd',
        'where',
        'whereis',
        'locate',
        'which',
        'type',
        'pwd',
        'stat',
        'file',
        'du',
        'df',
        # Read-only text utilities (BUG_0057) — no side effects, no filesystem writes.
        # `cat` caveat: reads arbitrary paths the agent could already read_file; truncation/
        # spillover covers size. `clip` is deliberately EXCLUDED (mutates user clipboard state).
        'echo',
        'cat',
        'wc',
        'sort',
        'uniq',
        'head',
        'tail',
        'diff',
        'basename',
        'dirname',
        'realpath',
        'date',
        'env',
        'printenv',
        'hostname',
        'whoami',
        'id',
        'uname',
        'test',
        'true',
        'false',
        # Read-only search utilities (writes only to stdout; no -exec-style escape).
        'findstr',
        'grep',
        'egrep',
        'fgrep',
        # Windows read-only inspection (BUG_0180) — process/network listing, no writes.
        'tasklist',
        'netstat',
        # Read-only PowerShell cmdlets (BUG_0180). The primary word is lowercased
        # before lookup (see _is_structurally_safe_shell_command), so these are
        # stored in lowercase even though PowerShell cmdlets are case-insensitive.
        # `powershell`/`pwsh` wrappers are rejected above, so these only match when
        # the cmdlet is the primary word of the command.
        # Caveat (same as `cat` above): they read arbitrary paths the agent could
        # already read_file; no side effects, no filesystem writes.
        'get-childitem',
        'get-content',
        'get-process',
        'get-service',
        'get-item',
        'test-path',
        'select-string',
        # Deliberately NOT blanket-allowed (side-effect capable) — arg-scoped
        # conservatively by _check_conditional_command (curl GET-only /
        # `python -c` read-only snippet); any other invocation falls through to
        # the Security guard. See _CONDITIONALLY_SAFE_COMMANDS below.
    }

    # Policy: any command safe as a primary is also safe as a pipe stage.
    # Effective set used by _validate_pipeline_stages at BOTH call sites
    # (regular pipelines and git pipelines). Derived dynamically from the two
    # allow-lists so the policy can never drift if either set changes. Must be
    # defined AFTER both base sets above. Keeps _SAFE_PIPE_COMMANDS itself
    # untouched — tests and __help text reference it directly.
    _PIPE_STAGE_COMMANDS: set = _SAFE_PIPE_COMMANDS | _SAFE_PRIMARY_COMMANDS

    # Auto-approval allow-list for the `powershell -Command "<program>"` /
    # `pwsh -Command "<program>"` wrapper form (BUG_0591). A cmdlet belongs in
    # this set ONLY if it is genuinely read-only — no write/exec side effects and
    # no script-block argument. Aliases that map to destructive cmdlets (`del`,
    # `ni`, `ri`, `cp`, `mv`, ...) and every write/exec cmdlet (`remove-item`,
    # `set-content`, `new-item`, `invoke-expression`/`iex`, ...) are deliberately
    # NOT listed and are refused by absence (rule 3), not by name matching.
    _SAFE_POWERSHELL_CMDLETS: set[str] = {
        # File / content / path inspection
        'get-childitem',
        'get-content',
        'get-item',
        'get-itemproperty',
        'get-itempropertyvalue',
        'get-filehash',
        'get-acl',
        'test-path',
        'resolve-path',
        'convert-path',
        'join-path',
        'split-path',
        # System / environment / process / service inspection
        'get-process',
        'get-service',
        'get-hotfix',
        'get-date',
        'get-host',
        'get-location',
        'get-culture',
        'get-uiculture',
        'get-timezone',
        'get-psdrive',
        'get-psprovider',
        'get-module',
        'get-alias',
        'get-executionpolicy',
        # Networking / port inspection
        'get-nettcpconnection',
        'get-netudpendpoint',
        'get-netipaddress',
        'get-netadapter',
        'get-dnsclientcache',
        # Pipeline filters / formatting / read-only transforms. Script-block
        # arguments cannot be passed to these because rule 2 denies { } $ (etc.).
        'select-string',
        'select-object',
        'where-object',
        'measure-object',
        'sort-object',
        'get-unique',
        'group-object',
        'compare-object',
        'format-table',
        'format-list',
        'format-wide',
        'out-string',
        'out-null',
        'convertto-json',
        'convertto-csv',
        'get-command',
        'get-member',
    }

    # Matches a WHOLE `powershell|pwsh [-flags…] (-Command|-c) "<program>"` command
    # and captures <program> in group 5. The trailing `\Z` rejects anything after
    # the closing quote (a second command such as `'… "…" ; rm x'` → no match →
    # not auto-approved). Group 4 is the opening quote; `\4` is the closing-quote
    # backreference. NOTE: the ticket's example used `\3`, but group 3 is
    # `(-Command|-c)`, so `\3` can never match a quoted program; `\4` is the
    # correct quote backreference and preserves the stated intent.
    # The flags group matches only a flag token — `-` then a letter then only word
    # chars / `:` / `-`. A broader `-\S+` let a shell metacharacter hide inside a
    # "flag" (e.g. `powershell -No|del -Command "…"` parses in cmd.exe as
    # `powershell -No | del …`, a destructive pipe stage), so we exclude `|`/`;`/`&`.
    # The wrapper quote MUST be a double quote and the program may contain no
    # double quote (`[^"]*`): cmd.exe does NOT honor single quotes, and an embedded
    # `"` toggles cmd.exe's quote state, so a later `|` would be re-parsed by
    # cmd.exe as a real cmd pipe (e.g. running a same-named .bat/.exe from cwd/PATH).
    # Whitespace in the wrapper is spaces/tabs only (no CR/LF/control injection).
    _POWERSHELL_PROGRAM_RE = re.compile(
        r'^(powershell|pwsh)[ \t]+((?:-[A-Za-z][\w:-]*[ \t]+)*)(-Command|-c)[ \t]+(")([^"]*)\4[ \t]*\Z',
        re.IGNORECASE,
    )

    # Destructive `find` action flags — any of these makes a find command
    # non-read-only (SEC-01). `-exec`/`-execdir`/`-ok`/`-okdir` execute commands and
    # `-delete` bulk-deletes. The file-WRITING output predicates below (fprint/fprint0/
    # fprintf/flprint/fls/flprintf/flnprintf) write to an ARBITRARY FILE passed as their
    # own argument — NOT a shell `>` redirect, so `_extract_shell_redirect_targets` never
    # sees them and they can overwrite/create any path (same containment break as
    # `-delete`). The stdout-only variants (-print/-print0/-printf/-ls) are deliberately
    # NOT listed here (they write to stdout only).
    _FIND_DESTRUCTIVE_FLAGS: tuple = (
        '-delete', '-exec', '-execdir', '-ok', '-okdir',
        '-fprint', '-fprint0', '-fprintf', '-flprint', '-fls', '-flprintf', '-flnprintf',
    )

    # Conditionally-safe commands (BUG_0180 follow-up): side-effect capable, so
    # NOT in _SAFE_PRIMARY_COMMANDS (no blanket allow) and NOT in
    # _PIPE_STAGE_COMMANDS (a piped curl/python is a producer → guard). Auto-
    # approved only when _check_conditional_command proves the invocation is
    # read-only (curl GET-only / `python -c` with a read-only snippet).
    _CONDITIONALLY_SAFE_COMMANDS: set = {'curl', 'python', 'python3'}

    # curl flags that imply a write/side-effect (any one → guard). --data*/--form*
    # are prefix-matched to cover --data-urlencode, --form-string, etc.
    _CURL_WRITE_FLAGS: frozenset = frozenset(
        {'-d', '-F', '--upload-file', '-o', '-O', '--output', '--remote-name',
         '--dump-header', '--cookie-jar'})
    _CURL_WRITE_PREFIXES: tuple = ('--data', '--form', '--trace')
    # -X/--request consume a method value; only GET/HEAD are read-only.
    _CURL_REQUEST_FLAGS: frozenset = frozenset({'-X', '--request'})
    _CURL_SAFE_METHODS: frozenset = frozenset({'GET', 'HEAD'})
    # Write letters inside a bundled short flag. Covers -d/-F/-o/-O (data/form/
    # output/download), -D (dump-header to file), -c (cookie-jar file), -T
    # (upload-file) — any bundled combination of these is a side effect.
    _CURL_WRITE_SHORT_CHARS: frozenset = frozenset('dFoODcT')

    # `python -c` snippet markers that imply a side effect (substring match).
    # A bare `import os`/`import shutil`/`import subprocess` (and `from … import`)
    # is checked separately (see _python_c_is_readonly) because the module name
    # alone exposes write/network APIs even when no specific call is made.
    _PY_WRITE_MARKERS: tuple = (
        'subprocess', 'shutil', 'socket', 'requests', 'urllib', 'tempfile',
        'os.remove', 'os.unlink', 'os.rename', 'os.rmdir', 'os.makedirs',
        'os.system', 'os.popen', 'os.mkdir', 'os.exe',
        # dynamic code / attribute access that can reach any API: __import__
        # (e.g. __import__('os')), exec/eval/compile of an arbitrary string,
        # getattr (e.g. getattr(os, 'remove')), and the globals()/vars() dicts.
        '__import__', 'exec(', 'eval(', 'compile(', 'getattr(',
        'globals(', 'vars(',
    )

    # Redirect operator: optional fd prefix (2>, 1>), the bash &> "both" form,
    # then a single or double >. Does NOT match && or || (no > present).
    _REDIRECT_RE: 're.Pattern[str]' = re.compile(r'(?:\d*|&)>>?')

    @staticmethod
    def _extract_shell_redirect_targets(cmd: str) -> tuple[bool, list[str]]:
        """Scan the FULL command for redirect operators; classify their targets.

        Returns ``(well_formed, real_file_targets)``:
          - ``well_formed=False`` → the command contains a malformed or ambiguous
            redirect (bare ``>``, an unbalanced quote such as ``echo "a>b"`` /
            ``awk 'a>b'`` / ``git log --format='%h>%s'``, a glued operator like
            ``sort -k>1``, or an unresolvable target such as ``$VAR``/globs/``~``/
            process substitution). Such commands must be rejected.
          - ``real_file_targets`` are the quote-stripped, metacharacter-trimmed
            tokens that are genuine file sinks. Null-device (``/dev/null``, ``NUL``)
            and fd-duplication (``2>&1``, ``>&2``) sinks are skipped. Order is
            preserved; duplicates are deduplicated by ``os.path.normcase``.

        This is a *pure* classification: it never consults the filesystem. Whether a
        non-empty target list is safe is decided at runtime by
        :meth:`evaluate_shell_command_safety` (new file inside a writable root).
        """
        targets: list[str] = []
        seen: set[str] = set()
        for m in ShellMixin._REDIRECT_RE.finditer(cmd):
            # 1. Accept a quoted token so `> "my file.txt"` is one target.
            target_match = re.match(r'\s*("[^"]*"|\'[^\']*\'|\S+)', cmd[m.end():])
            if not target_match:
                return (False, [])  # bare `>` / no target → malformed
            token = target_match.group(1)

            # 2. Quote balance: an odd number of " or ' means the `>` was inside
            #    quotes (echo "a>b", awk 'a>b', git log --format='%h>%s'). Reject.
            if token.count('"') % 2 or token.count("'") % 2:
                return (False, [])
            # Strip exactly one matched surrounding pair, if present.
            if len(token) >= 2 and token[0] in '"\'' and token[-1] == token[0]:
                token = token[1:-1]

            # 3. Trim trailing metacharacters glued to the target so
            #    `git diff > patch.diff; wc -l patch.diff` yields `patch.diff`.
            token = token.rstrip(';|&<>')

            # 4. Sink classification (unchanged semantics): fd-duplication and the
            #    exact null device are not files.
            if token.startswith('&'):
                continue
            if token.lower() in ('/dev/null', 'nul'):
                continue

            # Nothing left after trimming (e.g. `> ;`) → malformed.
            if not token:
                return (False, [])

            # 5. Ambiguity veto (fail closed): targets that cannot be resolved to a
            #    definite path at validation time. NOTE: no space here — a space can
            #    only appear inside an already-delimited quoted token (legitimate, e.g.
            #    "my file.txt"); unquoted tokens never contain spaces.
            if any(c in '()`$*?[]{}~!\n' for c in token):
                return (False, [])

            # 6. Standalone-operator rule: a real-file target's operator must be
            #    preceded by whitespace or be at position 0. A glued operator
            #    (`-k>1`, `a>b`) is ambiguous. Applied only to real-file sinks, so
            #    null/fd sinks with a glued operator (e.g. `echo hi> /dev/null`)
            #    are unaffected.
            op_start = m.start()
            if op_start != 0 and not cmd[op_start - 1].isspace():
                return (False, [])

            # 7. Append (dedup by normcase).
            key = os.path.normcase(token)
            if key not in seen:
                seen.add(key)
                targets.append(token)
        return (True, targets)

    @staticmethod
    def _windows_single_ampersand_positions(cmd: str) -> list[int]:
        """Indices of standalone cmd.exe ``&`` separators in ``cmd``.

        Unlike POSIX, a Windows cmd.exe ``&`` is an unconditional sequential
        command separator, not backgrounding. Only ``&`` outside double quotes
        counts (cmd.exe does not treat single quotes as quoting). The ``&`` of an
        fd-duplication (``2>&1`` / ``>&2``) and both ampersands of ``&&`` are not
        standalone separators.
        """
        positions: list[int] = []
        in_double_quotes = False
        for i, ch in enumerate(cmd):
            if ch == '"':
                in_double_quotes = not in_double_quotes
                continue
            if ch != '&' or in_double_quotes:
                continue
            prev_ch = cmd[i - 1] if i > 0 else ''
            next_ch = cmd[i + 1] if i + 1 < len(cmd) else ''
            if prev_ch not in ('&', '>') and next_ch != '&':
                positions.append(i)
        return positions

    @staticmethod
    def _has_windows_single_ampersand_separator(cmd: str) -> bool:
        """True if ``cmd`` contains a standalone cmd.exe ``&`` chain separator."""
        return bool(ShellMixin._windows_single_ampersand_positions(cmd))

    @staticmethod
    def _split_command_chain(cmd: str) -> list[str]:
        """Split a command into its chained segments.

        Recognizes ``&&``, ``;`` and ``||`` everywhere (the prior behavior) and,
        on Windows, a standalone cmd.exe ``&`` separator outside double quotes.
        """
        segments = re.split(r'\s*(?:&&|;|\|\|)\s*', cmd)
        if not ON_WINDOWS:
            return segments
        pieces: list[str] = []
        for segment in segments:
            start = 0
            for pos in ShellMixin._windows_single_ampersand_positions(segment):
                pieces.append(segment[start:pos].strip())
                start = pos + 1
            pieces.append(segment[start:].strip())
        return [piece for piece in pieces if piece]

    @staticmethod
    def _is_structurally_safe_shell_command(command: str) -> bool:
        """Structural (pure) safety check — no filesystem, no instance state.

        Returns True iff the command is well-formed and every pipeline/chain
        segment uses only read-only vocabulary. A well-formed redirect to a real
        file does NOT make this False; it is reported as a target by
        :meth:`_extract_shell_redirect_targets` and decided at runtime. Malformed
        or ambiguous redirects (bare ``>``, ``echo "a>b"``, ``sort -k>1``,
        ``$VAR``/globs) DO make this False.

        Handles:
          - Basic commands: ls, find, dir, tree, pwd, stat, etc.
          - Git commands: git diff, git status, git log, etc.
          - cd && git pattern: cd <path> && git <command>
          - Pipes: git diff --stat | grep 'changed'
          - Async shell control commands: __status, __kill, __ctrl_c, __heartbeat=N
        """
        cmd = command.strip()
        if not cmd:
            return False

        # Async shell control commands are always safe
        if cmd in ShellMixin._CONTROL_COMMANDS or cmd.startswith(ShellMixin._CONTROL_HEARTBEAT_PREFIX):
            return True

        # Subshell execution: $(...) or backticks
        if '$(' in cmd or '`' in cmd:
            return False

        # Redirections: a well-formed redirect to a real file is NOT a rejection
        # here — it is collected as a target and decided at runtime. Only
        # malformed/ambiguous redirects reject.
        well_formed, _targets = ShellMixin._extract_shell_redirect_targets(cmd)
        if not well_formed:
            return False

        # Background processes: standalone & that is not part of && nor part of an
        # fd-duplication (i.e. a & directly following a >, as in 2>&1 or >&2). On
        # POSIX a standalone & backgrounds the pipeline so reject it. On Windows
        # cmd.exe the same token is an unconditional sequential command separator
        # (not background); the chain split below validates each segment instead.
        if not ON_WINDOWS and re.search(r'(?<![>&])&(?!&)', cmd):
            return False

        # ── Strip "cd <path> &&" prefix ──
        stripped_cmd = ShellMixin._strip_cd_prefix(cmd)

        # ── PowerShell wrapper: classify in place (BUG_0591) ──
        # A powershell/pwsh program lives entirely inside the quotes, so it must be
        # classified BEFORE the &&/;/|| chain split below — otherwise a ';' or '&'
        # inside the quoted program would be mis-split as shell chaining. Only a
        # provably read-only `|`-pipeline auto-approves; anything else returns
        # False here (falls through to manual approval upstream). This supersedes
        # the old blanket `powershell`/`pwsh` primary reject (now dead — see below).
        _first_word = stripped_cmd.split(None, 1)[0].lower() if stripped_cmd else ''
        if _first_word in ('powershell', 'pwsh'):
            return ShellMixin._classify_powershell_command(stripped_cmd)

        # Conditionally-safe commands (curl/python/python3) are side-effect
        # capable, so they are NOT blanket-allowed. Arg-scope them
        # conservatively and decide BEFORE the chain split: a `python -c` snippet
        # may contain `;`/`&&`/`||` inside its quotes, which the chain split below
        # would otherwise mis-parse as separators. Two conservative guards:
        #   - a pipeline (`|`) makes the primary a producer (curl/python are NOT in
        #     _PIPE_STAGE_COMMANDS) → any piped form falls through to the guard;
        #   - an UNQUOTED `;`/`&&`/`||` after the primary is a real command chain,
        #     so the trailing segments (e.g. `curl x && rm -rf /`) are NOT validated
        #     by the arg-scoping and must fall through to the guard.
        _first_words = stripped_cmd.split('|')[0].split()
        if _first_words and _first_words[0].lower() in ShellMixin._CONDITIONALLY_SAFE_COMMANDS:
            if ('|' not in stripped_cmd
                    and not ShellMixin._has_unquoted_chain_separator(stripped_cmd)
                    and ShellMixin._check_conditional_command(
                        _first_words[0].lower(), _first_words)):
                return True
            return False

        # Handle remaining chaining after stripping cd prefix: split on &&, ;, ||
        # and (on Windows) a standalone cmd.exe & separator, then recursively
        # validate each segment. Since the global checks (subshells, redirects,
        # POSIX background) already ran on the full command above, each segment
        # is independently validated here for primary + pipeline safety.
        has_windows_amp_chain = (
            ON_WINDOWS and ShellMixin._has_windows_single_ampersand_separator(stripped_cmd)
        )
        if ('&&' in stripped_cmd or ';' in stripped_cmd or '||' in stripped_cmd
                or has_windows_amp_chain):
            segments = ShellMixin._split_command_chain(stripped_cmd)
            for seg in segments:
                seg = seg.strip()
                if not seg:
                    continue
                if not ShellMixin._is_structurally_safe_shell_command(seg):
                    return False
            return True

        # Split into pipeline stages
        pipeline = stripped_cmd.split('|')

        first_cmd_part = pipeline[0].strip()
        words = first_cmd_part.split()
        if not words:
            return False

        primary_cmd = words[0].lower()

        # Check for "cmd /c" wrappers. cmd/command.com wrappers are always rejected
        # (cmd runs arbitrary batch/executables and is not classified here).
        # powershell/pwsh wrappers are NOT rejected here anymore — they are classified
        # by _classify_powershell_command earlier in this method (BUG_0591), which
        # auto-approves only a provably read-only `|`-pipeline.
        if primary_cmd in ('cmd', 'command.com'):
            return False

        # ── Git command handling ──
        if primary_cmd == 'git':
            return ShellMixin._check_git_command(words, pipeline)

        # ── Regular command handling ──
        if primary_cmd not in ShellMixin._SAFE_PRIMARY_COMMANDS:
            return False

        # Destructive `find` action flags make the command non-read-only (SEC-01).
        # `-exec`/`-ok` were already blocked; `-delete` (bulk delete) and
        # `-execdir`/`-okdir` (execute in the found directory) are the destructive
        # flags that must be denied. Scan EVERY `find` pipeline stage (GNU find
        # ignores stdin, so `producer | find . -delete` still deletes — a primary-only
        # guard would miss it). Match whole argv tokens, since flags are always discrete
        # tokens; this keeps `-name *-delete*` (a search pattern) from a false positive.
        for stage in pipeline:
            stage_words = stage.strip().lower().split()
            if stage_words[:1] == ['find'] and any(w in ShellMixin._FIND_DESTRUCTIVE_FLAGS for w in stage_words[1:]):
                return False

        # Validate pipe stages are safe (any primary-safe command is also a valid stage)
        if not ShellMixin._validate_pipeline_stages(pipeline, ShellMixin._PIPE_STAGE_COMMANDS):
            return False

        return True

    @staticmethod
    def _classify_powershell_command(cmd: str) -> bool:
        """True iff ``cmd`` is a single, provably read-only ``powershell -Command
        "<program>"`` / ``pwsh -Command "<program>"`` pipeline (BUG_0591).

        Three conjunctive rules (ALL must hold, else False → manual approval):
          1. Single pipeline: the quoted program must contain no ``;`` or ``&``
             (no statement chaining or backgrounding).
          2. Character-class deny: the program must contain none of
             ``$ ( ) { } [ ] @ >`` nor a backtick nor a newline — the characters
             PowerShell needs for variables, subexpressions, script blocks, type
             accelerators, splatting, method calls, and redirection, any of which
             can execute code or write to disk — and none of the cmd.exe
             metacharacters ``"``, ``%``, ``!``, ``^``; control chars are denied
             across the whole command.
          3. Read-only cmdlet allow-list: every non-empty ``|``-separated stage's
             first token (lowercased) must be in ``_SAFE_POWERSHELL_CMDLETS``;
             empty stages and an empty program are rejected.

        Anything that does not match the anchored wrapper regex (unquoted or
        single-quoted program, embedded double quote, trailing content after the
        closing quote, missing ``-Command``/``-c``) is rejected. Fail-closed: an
        unrecognised shape always returns False.
        """
        # Reject ANY control character / non-space/tab whitespace anywhere in the
        # wrapper or program. Python's str.split() treats CR/VT/etc. as whitespace,
        # so a CR between an allowed cmdlet and a write cmdlet would leave the
        # stage's first token allow-listed while PowerShell may treat it as a line
        # break. Also keeps cmd.exe-level line breaks out of the wrapper.
        if any(
            ch not in ' \t'
            and (ch.isspace() or ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F)
            for ch in cmd
        ):
            return False
        match = ShellMixin._POWERSHELL_PROGRAM_RE.match(cmd.strip())
        if not match:
            return False
        program = match.group(5)
        # Rule 1: single `|`-pipeline only — reject statement chaining / backgrounding.
        if ';' in program or '&' in program:
            return False
        # Rule 2: reject any character that enables code execution, method calls,
        # script blocks, type accelerators, subexpressions, splatting, or redirection,
        # plus the cmd.exe metacharacters we don't need inside a quoted program:
        # `"` (breaks cmd.exe quoting / `[^"]*` already excludes it), `%` (cmd.exe
        # environment expansion happens inside double quotes), `!` (delayed
        # expansion), `^` (cmd.exe escape).
        if any(
            ch in program
            for ch in ('$', '(', ')', '{', '}', '[', ']', '@', '`', '\n', '\r', '>', '"', '%', '!', '^')
        ):
            return False
        # Rule 3: every pipeline stage must begin with a known read-only cmdlet.
        # Reject empty programs and empty stages (`|`, `||`, leading/trailing `|`).
        stages = program.split('|')
        if not program.strip() or any(not stage.strip() for stage in stages):
            return False
        for stage in stages:
            if stage.split()[0].lower() not in ShellMixin._SAFE_POWERSHELL_CMDLETS:
                return False
        return True

    @staticmethod
    def _classify_shell_command(command: str) -> tuple[bool, list[str]]:
        """Three-way structural classification of a shell command.

        Returns ``(structural_ok, real_file_targets)``:
          - ``structural_ok=False`` → hard reject (malformed / ambiguous / unsafe
            vocabulary). ``real_file_targets`` is empty in this case.
          - ``structural_ok=True`` with an empty target list → fully read-only,
            unconditionally safe to auto-approve.
          - ``structural_ok=True`` with a NON-EMPTY target list → *conditionally*
            safe: the command is read-only except that it redirects to one or more
            real files. This is NOT an approval decision — it is approved only if
            :meth:`evaluate_shell_command_safety` proves every target is a NEW
            file inside a writable root. Do not mistake "conditional" for "approved".
        """
        ok = ShellMixin._is_structurally_safe_shell_command(command)
        if not ok:
            return (False, [])
        well_formed, targets = ShellMixin._extract_shell_redirect_targets(command)
        return (well_formed, targets if well_formed else [])

    @staticmethod
    def _is_safe_readonly_shell_command(
        command: str, *, precomputed: tuple[bool, list[str]] | None = None
    ) -> bool:
        """Strict read-only predicate — semantically UNCHANGED from before.

        Kept as a strict subset of :meth:`_classify_shell_command` so every
        existing caller and test keeps its current expectation: a real-file
        redirect still returns False here. The widened approval decision (new
        file inside a writable root) lives in
        :meth:`evaluate_shell_command_safety`; restricted/system-invoked agents
        must keep using THIS bool. ``precomputed`` optionally supplies an
        already-computed ``(structural_ok, targets)`` from :meth:`_classify_shell_command`
        so a caller that classified the command once (the sync gate) does not re-scan it;
        the default (no precomputed) path is byte-for-byte identical for all existing callers.
        """
        if precomputed is not None:
            ok, targets = precomputed
        else:
            ok, targets = ShellMixin._classify_shell_command(command)
        return ok and not targets

    @staticmethod
    def _format_help(restricted: bool = False) -> str:
        """Return a formatted list of auto-approved shell commands/patterns for __help.

        Rendered directly from the class-level allow-list sets so the output can never
        drift from what ``evaluate_shell_command_safety`` actually auto-approves — the
        widened policy (read-only commands PLUS a new-file redirect inside a writable
        root). The strict ``_is_safe_readonly_shell_command`` bool is NARROWER and is
        NOT the source of truth for the approval decision; do not cite it here.
        """
        def _join(items):
            return ', '.join(sorted(items))

        banner = ('[RESTRICTED MODE] You are a system-invoked agent. ONLY the read-only '
                  'commands below will run; everything else is REJECTED (no user approval).') \
            if restricted else \
            '[NORMAL MODE] Commands below run WITHOUT approval. Anything else prompts the user.'

        lines = [
            'shell_cmd auto-approval reference',
            '=' * 40,
            banner,
            '',
            'Primary read-only commands:',
            f"  {_join(ShellMixin._SAFE_PRIMARY_COMMANDS)}",
            '',
            "Git subcommands — run as 'git <subcommand> ...':",
            f"  {_join(ShellMixin._SAFE_GIT_SUBCOMMANDS)}",
            '  (verbs that mutate by default auto-approve ONLY with an explicit '
            'read-only sub-action: '
            + '; '.join(f"git {k} {'/'.join(sorted(v))}"
                        for k, v in sorted(ShellMixin._SAFE_GIT_SUBCOMMAND_READONLY_SUBACTIONS.items()))
            + ' — anything else (including the bare verb) prompts)',
            '',
            'Allowed git flags before the subcommand:',
            f"  {_join(ShellMixin._GIT_FLAGS)}",
            '',
            'Dangerous git args that are BLOCKED (per subcommand):',
        ]
        for sub in sorted(ShellMixin._DANGEROUS_GIT_ARGS):
            lines.append(f"  git {sub}: {' '.join(sorted(ShellMixin._DANGEROUS_GIT_ARGS[sub]))}")
        lines += [
            '',
            "Safe pipe/filter stages (anything after a '|'):",
            # Any primary-safe command is also a valid stage, so list the union.
            f"  {_join(ShellMixin._PIPE_STAGE_COMMANDS)}",
            '',
            'Allowed patterns:',
            "  - 'cd <path> && <cmd>' or 'cd <path>; <cmd>' prefix (single command after)",
            "  - pipelines: '<safe cmd> | <safe filter> | ...'",
            '  - redirections to /dev/null, NUL, or file descriptors (e.g. 2>/dev/null, 2>&1) are allowed',
        ]
        if not restricted:
            lines += [
                '  - redirections to a NEW file inside your writable workspace are auto-approved and the file',
                '    becomes owned by you; redirecting over an EXISTING file, or to a path outside your writable',
                '    folders, still requires approval',
            ]
        lines += [
            '',
            'Async shell control commands:',
            f"  {_join(ShellMixin._CONTROL_COMMANDS)}, __heartbeat=N",
            '  (these require a tool_id from a previously launched async shell)',
            'Before a final output message, terminate async shells you are done with with `__kill` — an active async shell keeps the agent SLEEPING until it completes or its timeout passes.',
            '',
            "NOT allowed: subshells $(...)/`...`, background '&' (POSIX), redirections that overwrite an existing file",
            "  or target a non-writable/unresolvable path ($VAR, globs, ~, quoted or glued '>' as in \"a>b\"),",
            "  cmd/command.com wrappers, chained '&&'/'||'/';' beyond the cd prefix.",
            "  On Windows a standalone '&' is a sequential cmd.exe separator (not background), auto-approved",
            "  only when every '&'-separated segment is independently safe.",
            "  PowerShell — a single read-only pipeline IS auto-approved: 'powershell/pwsh -Command \"<program>\"'",
            "  (double quotes only; no embedded '\"' and no cmd metacharacters '%', '!', '^' or control chars).",
            "  Every '|'-separated stage must begin with an allow-listed read-only cmdlet and the program must",
            "  contain none of ';', '&', '$', '>', '(', ')', '{', '}', '[', ']', '@' or a backtick (and nothing",
            '  after the closing quote). Allowed PowerShell cmdlets:',
            f"    {_join(ShellMixin._SAFE_POWERSHELL_CMDLETS)}",
            '  Any other PowerShell — aliases (del/ni/ri), write cmdlets, script blocks, subexpressions,',
            '  embedded quotes, single-quoted wrapper, or a second command after the quote — still requires approval.',
        ]
        return '\n'.join(lines)

    def _agent_is_restricted(self, agent_name: str) -> bool:
        """True if the calling agent instance is system-invoked (restricted shell).

        Resolves ``agent_name`` against ``self.agent_pool.instances``. Requires a real dict
        of instances so that MagicMock pools (whose ``instances`` is an auto-attribute mock,
        not a dict) degrade to False — never blocks and never mis-flags a mock pool. A real
        instance built before this change simply lacks the attribute → False via getattr.
        """
        pool = getattr(self, 'agent_pool', None)
        if not pool or not hasattr(pool, 'instances'):
            return False
        instances = pool.instances
        if not isinstance(instances, dict):
            return False
        inst = instances.get(agent_name)
        return bool(getattr(inst, 'restricted_shell', False))

    @staticmethod
    def _strip_cd_prefix(cmd: str) -> str:
        """Strip 'cd <path> &&' or 'cd <path>;' prefix from a command.

        Handles both && and ; chaining after cd. Returns the command
        with the cd prefix removed, or the original cmd if no cd prefix.
        """
        # Two-step parse: find the first && or ;, check prefix starts with cd
        sep_match = re.search(r'\s*(&&|;)\s*', cmd)
        if sep_match:
            prefix = cmd[:sep_match.start()].strip()
            rest = cmd[sep_match.end():].strip()
            if prefix.lower().startswith('cd'):
                return rest
        return cmd

    @staticmethod
    def _extract_cd_target(cmd: str) -> str | None:
        """Return the target of a leading 'cd <target> &&'/'cd <target>;' prefix, or
        None if the command has no cd prefix. A targetless 'cd &&' returns '' so the
        caller distinguishes it from "no cd prefix" and rejects it (bare cd moves to
        $HOME). Mirrors _strip_cd_prefix's parse.

        On Windows the drive-change switch (``cd /d <path>``) is stripped first: it is
        part of the cd invocation, not the target, and leaving it in makes the
        containment resolver reject a legitimate read-only command. A bare ``cd /d``
        therefore yields '' and is rejected exactly like a bare ``cd``.
        """
        sep_match = re.search(r'\s*(&&|;)\s*', cmd)
        if sep_match:
            prefix = cmd[:sep_match.start()].strip()
            if prefix.lower().startswith('cd'):
                target = prefix[2:].strip()
                if ON_WINDOWS:
                    target = _CD_WINDOWS_FLAG_RE.sub('', target, count=1).strip()
                return target
        return None

    @staticmethod
    def _validate_pipeline_stages(pipeline: list, safe_commands: set) -> bool:
        """Validate that all pipe stages after the first use safe commands.

        Args:
            pipeline: List of pipeline stages (split by '|').
            safe_commands: Set of allowed pipe/filter command names.

        Returns:
            True if all pipe stages are safe (or there are no extra stages).
        """
        for stage in pipeline[1:]:
            stage_words = stage.strip().split()
            if not stage_words:
                continue
            if stage_words[0].lower() not in safe_commands:
                return False
        return True

    # ------------------------------------------------------------------
    # Conditionally-safe commands (curl / python / python3) — arg-scoped
    # read-only checks (BUG_0180 follow-up). Conservative: any doubt falls
    # through to the Security guard.
    # ------------------------------------------------------------------
    @staticmethod
    def _has_unquoted_chain_separator(cmd: str) -> bool:
        """True if ``cmd`` contains an UNQUOTED ``;``, ``&&``, or ``||``.

        A separator inside single or double quotes (e.g. a ``python -c`` snippet
        such as ``python -c "import json; print('x')"``) is data, not a command
        chain, so it does not count. Any unquoted separator means the command
        chains multiple statements, which a conditionally-safe primary (curl /
        python) must not silently absorb — the trailing segments are not
        arg-scoped, so the whole command falls through to the Security guard.
        """
        quote = None
        i = 0
        n = len(cmd)
        while i < n:
            c = cmd[i]
            if quote:
                if c == quote:
                    quote = None
                i += 1
                continue
            if c == '"' or (c == "'" and not ON_WINDOWS):
                quote = c
                i += 1
                continue
            if c == ';':
                return True
            if c == '&':
                # && and a standalone & (Windows cmd.exe chain separator, or POSIX
                # background) both chain statements. The & of an fd-duplication
                # (2>&1 / >&2) is not a separator.
                if i + 1 < n and cmd[i + 1] == '&':
                    return True
                if i == 0 or cmd[i - 1] != '>':
                    return True
            if c == '|' and i + 1 < n and cmd[i + 1] == '|':
                return True
            i += 1
        return False

    @staticmethod
    def _check_conditional_command(primary_cmd: str, words: list) -> bool:
        """Arg-scope a conditionally-safe command to decide if it is read-only.

        ``words`` is the whitespace-split first pipeline stage (``words[0]`` is the
        command). Safe only for a read-only invocation:
          - ``curl``: GET-only (see :meth:`_curl_is_get_only`).
          - ``python``/``python3``: ``-c <snippet>`` with a read-only snippet
            (see :meth:`_python_c_is_readonly`).
        Any other shape → False (fall through to the Security guard).
        """
        if primary_cmd == 'curl':
            return ShellMixin._curl_is_get_only(words)
        if primary_cmd in ('python', 'python3'):
            return ShellMixin._python_c_is_readonly(words)
        return False

    @staticmethod
    def _primary_is_network_capable(command: str) -> bool:
        """True when ANY chain segment's / pipeline stage's primary is a network-capable
        command (curl / python / python3), including behind an ``env`` wrapper.

        Scans every ``&&``/``;``/``||`` segment and every ``|`` stage within each, because
        the structural classifier validates each segment independently — so a network
        program in a LATER segment of a chain (``ls && curl http://evil/x``) is still
        reachable for a restricted agent, even though a first-word-only check would see the
        benign leading primary. Used by the restricted-agent gate (SEC-06) to deny exfil.
        Reuses ``_strip_cd_prefix`` and ``_CONDITIONALLY_SAFE_COMMANDS``; the latter is the
        single source of truth — if it gains an entry here, this gate tightens for free.
        """
        stripped = ShellMixin._strip_cd_prefix(command)
        cond = ShellMixin._CONDITIONALLY_SAFE_COMMANDS
        for seg in ShellMixin._split_command_chain(stripped):
            for stage in seg.split('|'):
                words = stage.split()
                if not words:
                    continue
                p = words[0].lower()
                if p in cond:
                    return True
                # Wrapper-bypass hardening (SEC-06 review): ``env`` is a blanket-safe
                # primary, so an env-wrapped network command (``env curl …``, ``env -i curl
                # …``, ``env FOO=bar python -c …``) reaches the restricted agent with the
                # network program buried behind ``env``. Conservatively, an ``env`` primary
                # is network-capable when ANY following token is a network program — this
                # also catches env's value-taking flags (``env -u VAR curl``), over-rejecting
                # only the implausible restricted-only case ``env ls curl``.
                if p == 'env' and any(w.lower() in cond for w in words[1:]):
                    return True
        return False

    @staticmethod
    def _curl_is_get_only(words: list) -> bool:
        """True iff the curl invocation is GET-only (reads a URL, no writes).

        ``words[0]`` is ``curl``; the rest are flags/URLs. Reject (→ guard) on ANY
        write flag:
          - bundled short flags containing a write letter (``-d``, ``-F``, ``-o``,
            ``-O``, and bundles like ``-LO``/``-sO``);
          - long-form write flags (``--output``, ``--remote-name``, ``--upload-file``,
            ``--dump-header``, ``--cookie-jar``, ``--data*``, ``--form*``, ``--trace*``);
          - a ``-X``/``--request`` whose method is not GET/HEAD (``-X POST``,
            ``-XPOST``, ``--request=DELETE``).
        Read flags (``-s``, ``-S``, ``-I``, ``-L``, ``-H <hdr>``, ``-G``, ``-w``)
        and bare URLs are allowed. ``--flag=value`` splits on the first ``=``; a
        ``-X``/``--request`` with no method value rejects conservatively.

        Known-uncovered tail (heuristic, not exhaustive): ``--stderr <file>``
        writes stderr to a file and is not in the write set, so it passes — an
        obscure edge, deliberately left to the guard's LLM review rather than
        chasing every curl flag.
        """
        tokens = words[1:]
        i = 0
        n = len(tokens)
        while i < n:
            tok = tokens[i]
            if tok.startswith('--'):
                flag, eq, value = tok.partition('=')
                if flag in ShellMixin._CURL_WRITE_FLAGS or \
                        any(flag.startswith(p) for p in ShellMixin._CURL_WRITE_PREFIXES):
                    return False
                if flag in ShellMixin._CURL_REQUEST_FLAGS:
                    if eq:
                        method = value
                    else:
                        method = tokens[i + 1] if i + 1 < n else None
                        if method is not None:
                            i += 1  # consume the separate method value
                    if method is None or method.upper() not in ShellMixin._CURL_SAFE_METHODS:
                        return False
                i += 1
                continue
            if tok.startswith('-') and len(tok) > 1:
                body = tok[1:]
                if body == 'X':
                    # -X GET / -X HEAD (separate method value).
                    method = tokens[i + 1] if i + 1 < n else None
                    if method is None:
                        return False  # -X with no method → conservative reject
                    i += 1  # consume the separate method value
                    if method.upper() not in ShellMixin._CURL_SAFE_METHODS:
                        return False
                elif body.startswith('X'):
                    # Glued form: -XGET / -XHEAD / -XPOST …
                    if body[1:].upper() not in ShellMixin._CURL_SAFE_METHODS:
                        return False
                elif 'X' in body:
                    return False  # mixed bundle carries a request flag → conservative
                elif any(ch in ShellMixin._CURL_WRITE_SHORT_CHARS for ch in body):
                    return False  # bundled write flag
                i += 1
                continue
            # bare URL / other argument
            i += 1
        return True

    @staticmethod
    def _python_c_is_readonly(words: list) -> bool:
        """True iff ``python -c <snippet>`` is heuristically read-only.

        ``words[0]`` is ``python``/``python3``. Safe ONLY when the first arg is
        ``-c`` and the joined snippet avoids write/network/file side-effect APIs:
        ``open()`` in a write/append mode, ``subprocess``/``shutil``/``socket``/
        ``requests``/``urllib``/``tempfile``, ``os.*`` write APIs, ``pathlib``,
        dynamic code (``__import__``/``exec``/``eval``/``compile``/``getattr``/
        ``globals``/``vars``), and a bare ``import``/``from … import`` of
        ``os``/``shutil``/``subprocess``/``pathlib``. ``python script.py`` (no
        ``-c``) and bare ``python`` reject. Any doubt → False (fall through to
        the guard).

        Known-uncovered tail (heuristic, not exhaustive): less-common network
        modules (``ftplib``, ``http.client``, ``httpx``) are not in the marker
        set, so a snippet that only touches those passes — an obscure edge left
        to the guard's LLM review.
        """
        args = words[1:]
        if not args or args[0] != '-c':
            # `python script.py` / `python3 -m foo` / bare `python` → arbitrary code.
            return False
        snippet = ' '.join(args[1:])
        if not snippet:
            return False

        if ShellMixin._snippet_has_write_open(snippet):
            return False
        for marker in ShellMixin._PY_WRITE_MARKERS:
            if marker in snippet:
                return False
        if 'pathlib' in snippet and '.write' in snippet:
            return False
        # A bare import of a side-effect-capable module is rejected even if the
        # snippet never calls a write API (conservative). Catches both
        # `import os` and `from os import system` (the latter exposes os.system);
        # `pathlib` is included because Path().touch/mkdir/rename/unlink/chmod/…
        # are filesystem mutations.
        for mod in ('os', 'shutil', 'subprocess', 'pathlib'):
            if re.search(r'\bimport\s+' + mod + r'\b', snippet) or \
                    re.search(r'\bfrom\s+' + mod + r'\s+import\b', snippet):
                return False
        return True

    @staticmethod
    def _snippet_has_write_open(snippet: str) -> bool:
        """True if the snippet opens a file for writing/appending.

        Scans each ``open(...)`` call. A single-argument ``open()`` is read mode
        (safe). A second-argument mode is safe only when it is a string literal
        with no write/append/update char (``w``/``a``/``x``/``+``); any other form
        (a variable, an expression) is rejected conservatively.
        """
        i = 0
        n = len(snippet)
        while i < n:
            start = snippet.find('open(', i)
            if start == -1:
                return False
            # Locate the matching close paren (depth-tracked, quote- and
            # backslash-escape-aware so a `)`/`"` inside a string literal is
            # not mis-counted, e.g. open("a)b", "w")).
            depth = 0
            end = -1
            quote = None
            j = start + 4
            while j < n:
                ch = snippet[j]
                if quote:
                    if ch == '\\' and j + 1 < n:
                        j += 2  # skip the escaped char
                        continue
                    if ch == quote:
                        quote = None
                    j += 1
                    continue
                if ch in ('"', "'"):
                    quote = ch
                    j += 1
                    continue
                if ch == '(':
                    depth += 1
                elif ch == ')':
                    depth -= 1
                    if depth == 0:
                        end = j
                        break
                j += 1
            if end == -1:
                return True  # unbalanced → conservative reject
            inner = snippet[start + 5:end]
            # An unescaped quote/escape inside the args means the mode is not a
            # clean literal we can classify → reject conservatively.
            if '\\' in inner:
                return True
            # Split top-level args (commas outside quotes/parens).
            args: list = []
            buf = ''
            quote = None
            pdepth = 0
            for c in inner:
                if quote:
                    if c == quote:
                        quote = None
                    buf += c
                elif c in ('"', "'"):
                    quote = c
                    buf += c
                elif c == '(':
                    pdepth += 1
                    buf += c
                elif c == ')':
                    pdepth -= 1
                    buf += c
                elif c == ',' and pdepth == 0:
                    args.append(buf.strip())
                    buf = ''
                else:
                    buf += c
            if buf.strip():
                args.append(buf.strip())
            # args[0] is the path; args[1] (if present) is the mode.
            if len(args) >= 2:
                mode = args[1]
                if mode.startswith('mode='):
                    mode = mode[5:].strip()
                if len(mode) >= 2 and mode[0] in ('"', "'") and mode[-1] == mode[0]:
                    if any(ch in mode[1:-1] for ch in 'wax+'):
                        return True
                else:
                    return True  # non-literal mode → conservative reject
            i = end + 1
        return False

    @staticmethod
    def _check_git_command(words: list, pipeline: list) -> bool:
        """Check if a git command is safe (read-only).

        Skips git flags before detecting the subcommand, then validates that
        the subcommand isn't followed by write-modifying arguments
        (e.g. stash drop, branch -d, tag -d).

        Args:
            words: Split words of the first pipeline stage.
            pipeline: All pipeline stages after splitting by '|'.

        Returns:
            True if the git command is read-only.
        """
        # Handle 'git' with no subcommand (shows help, safe)
        if len(words) == 1:
            return True

        # Flags that consume the next token as their value (space-separated)
        _flags_with_values = {'-c', '-C', '--git-dir', '--work-tree'}

        # Skip git flags to find the actual subcommand
        idx = 1  # words[0] is 'git'
        while idx < len(words):
            word = words[idx].lower()
            # Check for exact flag match or =-joined form (e.g. --git-dir=.git)
            flag = word.split('=', 1)[0]
            if flag not in ShellMixin._GIT_FLAGS:
                break
            if flag in _flags_with_values:
                if '=' in words[idx]:
                    idx += 1  # --git-dir=.git is one token
                elif idx + 1 < len(words):
                    idx += 2  # -c color.ui=always is two tokens
                else:
                    idx += 1
            else:
                idx += 1

        if idx >= len(words):
            return True  # git with only flags is safe

        subcommand = words[idx].lower()
        if subcommand not in ShellMixin._SAFE_GIT_SUBCOMMANDS:
            return False

        # BUG_0667: some allow-listed verbs mutate by default (e.g. bare
        # `git stash` == `git stash push`). Require an explicit read-only
        # sub-action; a bare verb or any other first token is demoted to
        # manual review. This also closes the first-arg-only weakness for
        # these verbs (flag-first forms like `git stash --help drop` fail).
        readonly_subactions = ShellMixin._SAFE_GIT_SUBCOMMAND_READONLY_SUBACTIONS.get(subcommand)
        if readonly_subactions is not None:
            next_token = words[idx + 1].lower() if idx + 1 < len(words) else None
            if next_token not in readonly_subactions:
                return False

        # Collect remaining arguments after the subcommand
        args = [w.lower() for w in words[idx + 1:]]

        # Validate subcommand-specific arguments. BUG_0670: scan the WHOLE argv,
        # not just args[0] — a read-only first token followed by a mutating flag
        # further along (e.g. `git branch --format '%(refname)' -D feat`) defeated
        # the old args[0]-only gate and was auto-approved. This is demotion-only:
        # `any(a in dangerous ...)` is a strict superset of the old
        # `args[0] in dangerous` test, so it can never grant approval.
        dangerous = ShellMixin._DANGEROUS_GIT_ARGS.get(subcommand, set())
        if any(a in dangerous for a in args):
            return False

        # BUG_0671 build-review: git's parse-options accepts unambiguous long-option
        # prefixes, so `--in-p`/`--in-pl`/`--in-pla` all resolve to `--in-place` (rc=0,
        # <file> rewritten to trailers-only) and slip past the exact match above.
        # Prefix-match the mutating flag for this verb ONLY (`--in-place` is the sole
        # interpret-trailers option starting with `--in-p`; `--i` is ambiguous → git
        # rc=129). Demotion-only — a strict superset of the exact test.
        if subcommand == 'interpret-trailers' and any(
                a.startswith('--in-p') for a in args):
            return False

        # BUG_0672: demote any `git branch` form carrying a leftover bare
        # positional after its read-only listing flag(s). The direct hole is
        # `--format <name>`: `git branch --format '%(refname)' newfeat` really
        # creates refs/heads/newfeat (rc=0). For the other listing flags the
        # trailing name is either refused by git (`--all <name>` exits 128) or a
        # pattern filter (`--list <name>`, rc=0 clean), but all are demoted
        # uniformly as deny-by-default — a false positive costs at most one extra
        # prompt, and neither the read-only peek (first token only) nor the token
        # deny scan above can reject a free-form positional name. Walk from the
        # validated read-only token (guaranteed a flag, so it never trips the
        # positional branch itself): a value-consuming flag (--format/--contains/
        # --sort/--color) swallows the following token as its own value,
        # unless joined with '=' or the flag is last; any remaining token not
        # starting with '-' is the bare positional → demote. Pure-listing forms
        # (no trailing positional) keep passing. Demotion-only.
        # Scoped to branch: tag/reflog positional forms are already denied by the
        # read-only peek, so widening beyond branch is redundant risk/out of scope.
        _branch_value_flags = {'--format', '--contains', '--sort', '--color'}
        if subcommand == 'branch':
            i = 0
            while i < len(args):
                token = args[i]
                if token in _branch_value_flags and i + 1 < len(args):
                    i += 2  # flag consumes the next token as its value
                    continue
                if not token.startswith('-'):
                    return False  # leftover bare positional → branch create
                i += 1

        # Validate pipe stages are safe (any primary-safe command is also a valid stage)
        return ShellMixin._validate_pipeline_stages(pipeline, ShellMixin._PIPE_STAGE_COMMANDS)

    # ------------------------------------------------------------------
    @staticmethod
    def _justification_negates_action(justification: str) -> bool:
        """Return True when a caller's justification explicitly refuses the action.

        BUG_0667 defense-in-depth: the auto-approve classifier is a pure command-
        string check and discards the justification, so a structurally-safe command
        whose justification says not to run it ("No — cancel; do not stash") was
        silently auto-approved. This lets the approval gates fail closed on an
        explicit refusal.

        DEMOTION-ONLY: callers may only use the result to set ``is_safe = False``;
        it must never be used to grant approval. A false positive therefore costs
        at most one extra human prompt (or a restricted-agent reject) and can never
        weaken a guard. The regex is anchored to imperative refusals; a bare "not"
        is intentionally not matched to keep false positives low.
        """
        if not justification:
            return False
        return ShellMixin._REFUSAL_RE.search(justification) is not None

    # ------------------------------------------------------------------
    @staticmethod
    def _detect_multiline_python(command: str) -> bool:
        """Check if a Python launcher's -c/-e argument contains a literal newline.

        Returns True when a ``python``/``python3``/``py`` command carries a ``-c``/``-e``
        script argument whose value spans a newline. cmd.exe treats an embedded newline
        as a command separator, so the child never receives the full script and the tool
        reports success with no output (BUG_0012).

        The old ``[^"]*\\n[^"]*`` regex could not match an argument containing an inner
        double-quote — the common case — so the hint never fired. This locates the flag
        with :data:`_PYTHON_C_FLAG_RE`, then walks the quoted argument tracking quote
        state (same model as :meth:`ShellCmd._split_command_stages`): a newline *inside*
        the argument's quotes is the signal, while an unquoted newline is a separator that
        ends the argument. Handles single- and double-quoted args and inner quotes of either
        kind. Single quotes are treated as argument boundaries here — unlike the
        ``;``→``&`` translator (which honors cmd's literal-``'`` semantics), a newline
        inside a single-quoted ``-c`` arg is still split by cmd.exe, so it must be flagged.
        Pure and side-effect-free; no host I/O.
        """
        m = _PYTHON_C_FLAG_RE.search(command)
        if not m:
            return False

        quote = None  # active quote char, or None when unquoted
        i = m.end()
        n = len(command)
        while i < n:
            ch = command[i]
            if quote:
                if ch == quote:
                    quote = None
                elif ch == '\n':
                    return True  # newline inside the quoted -c argument
            elif ch in ('"', "'"):
                quote = ch
            elif ch in (' ', '\t', '\n', '&', '|', ';'):
                return False  # unquoted whitespace/separator ends the argument
            i += 1
        return False

    @staticmethod
    def _multiline_python_hint() -> str:
        """Return a system hint for multi-line python -c usage on Windows."""
        return "[SYSTEM: Multi-line python -c detected. On Windows, use semicolons (;) instead of newlines inside quoted strings, e.g., python -c \"import sys; print(sys.version)\"]"

    def _configure_windows_utf8(self, command: str) -> Tuple[str, int]:
        """Prepend chcp 65001 to force CMD into UTF-8 mode on Windows.

        Returns:
            (modified_command, creationflags) tuple ready for subprocess.Popen.
        """
        return configure_windows_utf8(command, create_new_console=False)

    # ------------------------------------------------------------------
    def _terminate_process_tree_windows(self, pid: int, expect_root_exited: bool = False,
                                        exec_start: Optional[float] = None):
        """Kill a Windows process and all its descendants.

        Three-stage strategy to handle race conditions where children spawn
        new processes between termination passes:

          1. taskkill /F /T (first pass — kills the target and its whole tree;
             without /T the cmd.exe children survive the root kill)
          2. Brief sleep then a second taskkill /F — catches children that were
             spawned in the window between the first kill and process exit,
             since a dying process can fork new children before it fully terminates.
          3. WMIC sweep — discovers deeper descendants (grandchildren+) that may
             have been created during passes 1–2 and kills them individually
             (plain /F: these are leaf PIDs, see _run_taskkill). Discovered PIDs
             that are this process or an ancestor of ``pid`` are skipped: PID reuse
             can make the server look like a descendant of a dead wrapper, and
             killing it would take down the whole AgentCascade instance.

        When ``expect_root_exited`` is True the root is known already dead (a
        blocking command that finished normally), so passes 1 and 2 are skipped:
        taskkill on a dead root only logs spurious failures, and the WMIC sweep
        alone reaches the still-running grandchildren — a dead wrapper still owns
        them in the parent-PID map. False (default) keeps the full three-stage
        live-root kill used by the timeout and user-Stop paths.

        ``exec_start`` (``time.time()`` captured before the command launched)
        enables the BUG_0663 creation-time gate on the WMIC sweep: a discovered
        PID is killed only if its ``Win32_Process.CreationDate`` falls inside the
        command's lifetime window ``[exec_start − slack, now]``. A long-lived
        external process (e.g. a healthy backend) that predates the command is
        spared even when a stale/reused ``ParentProcessId`` reports it under the
        wrapper. ``None`` (default) leaves the sweep ungated — used by callers
        that have no reliable launch baseline (e.g. foreground-handle kills).
        """
        def _get_child_pids(parent_pid):
            """Query child PIDs of a given parent via WMIC."""
            res = subprocess.run(
                ['wmic', 'process', 'where', f'ParentProcessId={parent_pid}', 'get', 'ProcessId'],
                capture_output=True,
                text=True,
                timeout=5,
                encoding='utf-8',
                errors='replace',
            )
            pids = []
            for line in res.stdout.strip().split('\n'):
                line = line.strip()
                if line.isdigit():
                    pids.append(int(line))
            return pids

        if not expect_root_exited:
            # Closure gate: ``taskkill /T`` resolves the tree internally with no
            # exclusion support, so a protected PID (this process or an ancestor)
            # exposed in the root's closure by PID reuse would be killed along
            # with it. Only use /T when the closure walk proves no protected PID
            # is inside; on intersection (or an unanswerable query) fall through
            # to the individual guarded /F passes below.
            try:
                protected_pids = build_protected_kill_pids(
                    pid, _get_parent_pid_windows, max_depth=MAX_PROCESS_TREE_DEPTH)
                closure = set()
                to_check = [pid]
                depth = 0
                while to_check and depth < MAX_PROCESS_TREE_DEPTH:
                    next_level = []
                    for check_pid in to_check:
                        for cpid in _get_child_pids(check_pid):
                            if cpid not in closure and cpid != pid:
                                closure.add(cpid)
                                # Never descend into a protected PID: its
                                # subtree is not ours and must not be queried.
                                if cpid not in protected_pids:
                                    next_level.append(cpid)
                    to_check = next_level
                    depth += 1
                tree_flag_safe = not (closure & (protected_pids - {pid}))
            except Exception as e:
                logger.debug(f"[ProcessKill] shell: closure gate failed for PID {pid}: {e}")
                tree_flag_safe = False
            if tree_flag_safe:
                # First pass: taskkill with tree flag
                try:
                    result = _run_taskkill(pid, tree=True)
                    if result.returncode != 0:
                        logger.warning(f"taskkill returned code {result.returncode} for PID {pid}")
                except Exception as e:
                    logger.warning(f"taskkill failed for PID {pid}: {e}")
            else:
                logger.debug(
                    f"[ProcessKill] shell: skipping taskkill /T for PID {pid} "
                    f"(protected PID in closure or closure unprovable)")

            # Second pass: retry taskkill after brief delay
            time.sleep(TASKKILL_RETRY_DELAY)
            try:
                result = _run_taskkill(pid)
                if result.returncode != 0:
                    logger.debug(f"Second-pass taskkill returned code {result.returncode} for PID {pid}")
            except Exception as e:
                logger.debug(f"Second-pass taskkill failed (non-critical): {e}")

        # WMIC/CIM sweep for deeper descendants. Runs on EVERY path now — including
        # the normal-completion path (expect_root_exited=True), where this is the only
        # stage that reaches the still-running grandchildren. ``wmic`` is a deprecated
        # Windows 11 dependency: the sweep is best-effort and a no-op if it is absent.
        try:
            # Kill-safety guard: build the never-kill set BEFORE the closure runs.
            # Windows PID reuse can hand the (recently exited) wrapper's PID slot —
            # or a query race can report — a process that is actually ours (the
            # AgentCascade server, or one of its ancestors) as a child of that
            # wrapper; the unguarded sweep would then taskkill the server and the
            # instance dies silently. Filtering at discovery also prevents the walk
            # from descending into the server's subtree and enumerating its children.
            protected_pids = build_protected_kill_pids(pid, _get_parent_pid_windows,
                                                       max_depth=MAX_PROCESS_TREE_DEPTH)

            descendants: set = set()
            to_check = [pid]
            depth = 0

            # Recurse until no new children are found, bounded by max depth guard
            while to_check and depth < MAX_PROCESS_TREE_DEPTH:
                next_level = []
                for check_pid in to_check:
                    children = _get_child_pids(check_pid)
                    for cpid in children:
                        if cpid in protected_pids:
                            logger.debug(
                                f"[ProcessKill] WMIC sweep: skipping protected PID {cpid} "
                                f"(this process or an ancestor of tree root {pid})")
                            continue
                        if cpid not in descendants and cpid != pid:
                            descendants.add(cpid)
                            next_level.append(cpid)
                to_check = next_level
                depth += 1

            # BUG_0663 creation-time gate: a long-lived EXTERNAL process can enter
            # the descendants set through a stale/reused ParentProcessId (the sweep
            # trusts the PPID map, which is a mutable snapshot). Kill only PIDs the
            # gate confirms were created inside the command's lifetime window; a
            # process older than exec_start cannot be ours. This is ADDITIVE to the
            # protected_pids filter above and only ever REMOVES kill candidates.
            if exec_start is not None and descendants:
                killable, gate_skipped = killable_descendants_by_creation_time(
                    descendants, exec_start)
                for spid, reason in gate_skipped.items():
                    logger.debug(
                        f"[ProcessKill] WMIC sweep: skipped PID {spid} "
                        f"(creation-time gate: {reason})")
                descendants = killable

            # Kill discovered descendants individually (best effort)
            for dpid in descendants:
                try:
                    _run_taskkill(dpid, timeout=5)
                except Exception as e:
                    logger.debug(f"WMIC child kill failed (non-critical): {e}")
        except Exception as e:
            # Clean-completion reaps (expect_root_exited=True) run this sweep on every
            # blocking command; demote to debug so a missing/failing wmic can't spam the
            # WARNING log. Timeout/Stop (live root) keeps the WARNING.
            if expect_root_exited:
                logger.debug(f"WMIC descendant sweep failed (non-critical): {e}")
            else:
                logger.warning(f"WMIC descendant sweep failed: {e}")

    # ------------------------------------------------------------------
    def _terminate_shell_process(self, proc, expect_root_exited: bool = False,
                                 exec_start: Optional[float] = None) -> None:
        """Force-terminate a Popen started by execute_shell_command (best effort).

        Windows: kill the whole process tree (taskkill /F /T + WMIC sweep) so the
        cmd.exe wrapper's children die with it. POSIX: kill the process group,
        falling back to ``proc.kill()``. Shared by the timeout path and the
        user-Stop watcher so both kill identically.

        When ``expect_root_exited`` is True the shell wrapper is known to have
        already exited (normal completion). The group leader has been reaped, so
        ``os.getpgid`` would raise ESRCH; because start_new_session made it its own
        group leader (pgid == pid) we can ``os.killpg`` the stored PID to reach any
        in-group grandchild, and on Windows the dead-root taskkill passes are
        skipped (see _terminate_process_tree_windows). False (default) keeps the
        live-root kill used by timeout/Stop.

        ``exec_start`` (``time.time()`` captured before the command launched) is
        forwarded to the Windows tree-killer to enable the BUG_0663 creation-time
        gate on its WMIC sweep. ``None`` (default) leaves that sweep ungated.
        """
        if ON_WINDOWS:
            self._terminate_process_tree_windows(proc.pid, expect_root_exited=expect_root_exited,
                                                 exec_start=exec_start)
            return
        if expect_root_exited:
            # Leader already reaped → getpgid raises ESRCH; pgid == pid by
            # start_new_session, so killpg(pid) still signals the in-group orphans.
            try:
                logger.debug(f"[ProcessKill] shell-posix: killpg SIGKILL pgid={proc.pid} (root exited)")
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception as e:
                logger.debug(f"Unix process-group kill on exited root (no-op if group gone): {e}")
            return
        try:
            logger.debug(f"[ProcessKill] shell-posix: killpg SIGKILL pgid={os.getpgid(proc.pid)}")
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception as e:
            logger.debug(f"Unix process group kill failed (falling back to proc.kill): {e}")
            try:
                logger.debug(f"[ProcessKill] shell-posix: proc.kill() pid={proc.pid} (fallback)")
                proc.kill()
            except Exception as e:
                logger.debug(f"Process kill fallback failed (non-critical): {e}")

    # ------------------------------------------------------------------
    def _resolve_shell_redirect_targets(
        self, raw_targets: list[str], resolved_cwd
    ) -> tuple[bool, list[Path], str | None]:
        """Decide whether EVERY redirect target is a NEW file in a writable root.

        Returns ``(all_eligible, eligible_paths, block_reason)``. ``all_eligible`` is
        False if ANY target fails (all-or-nothing, D4). A target is eligible only when
        it resolves inside a writable root (``resolve_tool_path(mode='rw')``) AND does
        not already exist. Fail-closed: any resolution error → not eligible. ``block_reason``
        is None when all targets are eligible; otherwise it is a concise, human-facing
        fragment naming the FIRST offending target and the SPECIFIC condition that tripped
        (already-exists / outside-writable-roots), so the approval prompt is not misleading
        about which target caused it.
        """
        from agent_cascade.utils.tool_path_resolver import resolve_tool_path
        eligible: list[Path] = []
        for raw in raw_targets:
            # 1. Build the candidate. Absolute / virtual-prefix tokens pass through
            #    unchanged; relative tokens are joined with the ACTUAL shell cwd
            #    (resolved_cwd), not base_dir — the shell runs with cwd=resolved_cwd.
            #    The join only fixes *which* path is checked; containment is re-checked
            #    by resolve_tool_path below (a `..\..\x` join can still escape).
            candidate = raw
            is_abs = (Path(raw).is_absolute()
                      or raw.startswith('/workspace')
                      or raw.startswith('/extra_rw_')
                      or raw.startswith('/extra_ro_'))
            if not is_abs:
                candidate = os.path.join(str(resolved_cwd), raw)
            # 2. Resolve against the writable-root set. Any failure → not eligible.
            try:
                resolved = resolve_tool_path(candidate, mode='rw', agent_pool=self.agent_pool)
            except Exception as e:
                logger.debug('[shell_cmd] redirect target %r not writable: %s', raw, e)
                return (False, [],
                        f"the redirect target {raw!r} lies outside your writable folders "
                        f"(or cannot be resolved), so it is not auto-approved")
            # 3. Existing file (or directory) → overwrite → not eligible.
            if os.path.exists(resolved):
                logger.debug('[shell_cmd] redirect target %r already exists: %s', raw, resolved)
                return (False, [],
                        f"the redirect target {raw!r} already exists, so it would be "
                        f"overwritten rather than created as a new file")
            eligible.append(resolved)
        return (True, eligible, None)

    def evaluate_shell_command_safety(
        self, command: str, cwd: str, agent_name: str, resolved_cwd=None,
        precomputed: tuple[bool, list[str]] | None = None,
    ) -> tuple[bool, list[Path]]:
        """Single approval decision shared by every shell gate (sync/async/advisor).

        Returns ``(is_safe, new_file_paths)`` where ``is_safe`` is the FINAL
        approval decision: structurally safe AND (no real-file targets, OR every
        target is a new file inside a writable root). ``new_file_paths`` are the
        targets proven absent at validation time (only non-empty when is_safe is
        True via the new-file path). Restricted/system-invoked agents must NOT use
        this widened value at their hard-reject gate — see the two-variable wiring
        in :meth:`execute_shell_command`. ``precomputed`` optionally supplies an
        already-computed ``(structural_ok, targets)`` from :meth:`_classify_shell_command`
        so a caller that classified the command once (the sync gate) does not re-scan it.
        ``agent_name`` is part of the public API (tests pass it by keyword) but is reserved
        for the restricted-agent gate / future use; the new-file resolver itself does not
        read it.
        """
        # Local import (module already loaded app-wide): single place, reused by the
        # cd-target containment branch and the redirect-target cwd fallback below.
        from agent_cascade.utils.tool_path_resolver import resolve_tool_path
        if precomputed is not None:
            ok, targets = precomputed
        else:
            ok, targets = ShellMixin._classify_shell_command(command)
        if not ok:
            return (False, [])
        # SEC-01/SEC-05: a leading "cd <target> && ..." prefix moves the cwd; the
        # target must resolve within the allowed roots, else an auto-approved
        # read-only command escapes containment (e.g. `cd /etc && cat shadow`,
        # `cd / && find . -delete`). Checked before the no-target fast path so a
        # target-less read command (cat with no redirect) still gets validated.
        cd_target = ShellMixin._extract_cd_target(command)
        if cd_target is not None:
            if not cd_target:
                # Bare `cd && …` moves to $HOME, which we cannot cheaply prove is
                # inside the allowed roots → decline auto-approval (human gate).
                return (False, [])
            if resolved_cwd is None:
                try:
                    resolved_cwd = resolve_tool_path(cwd, mode='rw', agent_pool=self.agent_pool)
                except Exception:
                    return (False, [])
            cd_resolved = cd_target if os.path.isabs(cd_target) else os.path.join(str(resolved_cwd), cd_target)
            try:
                resolve_tool_path(cd_resolved, mode='ro', agent_pool=self.agent_pool)
            except Exception:
                # cd target resolves outside the allowed roots -> not auto-approvable.
                return (False, [])
        if not targets:
            return (True, [])
        # Resolve cwd (reuse the caller's if supplied to avoid double work).
        if resolved_cwd is None:
            try:
                resolved_cwd = resolve_tool_path(cwd, mode='rw', agent_pool=self.agent_pool)
            except Exception:
                # The caller's own "Invalid working directory" path fires first in
                # execute_shell_command; here we simply decline to widen.
                return (False, [])
        all_ok, paths, _reason = self._resolve_shell_redirect_targets(targets, resolved_cwd)
        return (all_ok, paths if all_ok else [])

    def _shell_dry_run_preview(self, command: str, resolved_cwd, redirect_targets) -> str:
        """Read-only command-echo + resolved-cwd + redirect-target preview for shell dry-run
        (BUG_0425). Mirrors the approval `description` composition in execute_shell_command but
        spawns NO process and requests no approval.
        """
        preview = (
            f"[DRY RUN] would execute (NOT run):\n"
            f"**CWD**: {resolved_cwd}\n"
            f"**Shell Command**:\n```bash\n{command}\n```"
        )
        if redirect_targets:
            _, _, _why = self._resolve_shell_redirect_targets(redirect_targets, resolved_cwd)
            if _why:
                preview += f"\n\nRedirect targets: {_why}"
        return preview

    # ------------------------------------------------------------------
    def _shell_failure_diagnostic(self, e: Exception, proc, stdout_chunks: List[str],
                                  stderr_chunks: List[str], effective_timeout,
                                  command: str) -> str:
        """BUG_0603: build a self-contained failure report for the catch-all handler of
        execute_shell_command.

        The old one-liner (`... execution failed: {str(e)}`) degenerated to a bare colon
        when the exception carried no message (e.g. a MemoryError while joining a huge
        output stream), leaving the agent with no exit code, no output and no clue which
        guard fired. Each fact gets its own line; captured streams are read through
        `_head_of_chunks` so the report stays bounded in BOTH context size and memory
        (this handler runs where an unbounded join is exactly what just failed).
        """
        _DIAG_OUTPUT_BYTES = 500   # cap per stream (local constant, not configurable)
        _DIAG_CMD_CHARS = 200      # cap on the echoed command

        msg = str(e)
        header = (f'Approved but execution failed — {type(e).__name__}'
                  f"{': ' + msg if msg else ' (no message)'}")
        lines = [header]

        if proc is None:
            lines.append('  exit code: unknown (process not spawned)')
        else:
            rc = getattr(proc, 'returncode', None)
            if rc is None:
                lines.append('  exit code: unknown (process killed / not finished)')
            else:
                lines.append(f'  exit code: {rc}')

        out = _head_of_chunks(stdout_chunks, _DIAG_OUTPUT_BYTES)
        err = _head_of_chunks(stderr_chunks, _DIAG_OUTPUT_BYTES)
        if out:
            lines.append(f'  stdout (first {_DIAG_OUTPUT_BYTES} bytes): {out!r}')
        if err:
            lines.append(f'  stderr (first {_DIAG_OUTPUT_BYTES} bytes): {err!r}')

        if isinstance(e, MemoryError):
            lines.append("  guard: output-size limit — the command's output likely "
                         'exceeded available memory (the sync pipe drain has no hard cap); '
                         'retry with a narrower command (e.g. read header-only, not a multi-GB stream).')
        lines.append(f'  wall-clock budget: {effective_timeout}s')
        lines.append(f'  command: {command[:_DIAG_CMD_CHARS]!r}')

        return '\n'.join(lines)

    # ------------------------------------------------------------------
    def execute_shell_command(
        self,
        command: str,
        justification: str,
        agent_name: str,
        cwd: str = '.',
        char_limit: int = 2000,
        timeout: Optional[int] = None,
        execution_mode: str = 'sync',
        before_execute: Optional[Callable[[], None]] = None,
        guard_is_first: bool = True,
        guard_is_last: bool = True,
        dry_run: bool = False,
    ) -> str:
        """Execute a shell command — auto-approved for safe read-only commands.

        dry_run=True (BUG_0425) returns a command-echo + resolved-cwd + redirect-target preview
        WITHOUT executing or requesting approval. Off (default) is unchanged.
        """
        try:
            from agent_cascade.utils.tool_path_resolver import resolve_tool_path
            resolved_cwd = resolve_tool_path(cwd, mode='rw', agent_pool=self.agent_pool)
        except Exception as e:
            return f"ERROR: Invalid working directory: {str(e)}"

        if len(command) > char_limit:
            return f"ERROR: Command exceeds maximum length of {char_limit} characters."

        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0 or
                                    timeout > MAX_SHELL_TIMEOUT):
            return f"ERROR: Invalid timeout value: {timeout}. Must be a positive integer between 1 and {MAX_SHELL_TIMEOUT}."
        effective_timeout = timeout if timeout is not None else DEFAULT_SHELL_TIMEOUT

        # Two-variable split (§4.1): `strict` is the UNCHANGED read-only bool and is
        # the ONLY thing the restricted-agent gate may consult (D5: system-invoked
        # agents never get the new-file allowance). `is_safe` is the widened decision
        # (new-file-in-writable-root) and feeds ONLY the auto-approve branch and the
        # AUTO-APPROVED prefix. `new_file_targets` are targets proven absent + writable.
        structural_ok, redirect_targets = ShellMixin._classify_shell_command(command)
        strict = ShellMixin._is_safe_readonly_shell_command(
            command, precomputed=(structural_ok, redirect_targets))
        is_safe, new_file_targets = self.evaluate_shell_command_safety(
            command, cwd, agent_name, resolved_cwd=resolved_cwd,
            precomputed=(structural_ok, redirect_targets))

        # BUG_0667 (defense-in-depth, demotion-only): if the caller's justification
        # explicitly refuses the action, demote auto-approval to manual review. Placed
        # BEFORE the restricted-agent gate below so system-invoked agents (which have
        # no human to prompt) fail closed via their own `not is_safe` reject rather
        # than reaching request_user_approval (documented deadlock for system agents).
        justification_refuses = ShellMixin._justification_negates_action(justification)
        if justification_refuses:
            is_safe = False

        # ── Restricted (system-invoked) agents: hard-reject non-read-only commands.
        #    No user approval prompt — there is no human in the loop for system agents. ──
        if self._agent_is_restricted(agent_name):
            if not strict:
                return ('REJECTED: Command not allowed for system agents. '
                        'Only read-only filesystem/git commands are permitted. '
                        'Use __help to see allowed commands.')
            # SEC-06 (restricted exfil): a system-invoked agent has no human in the loop, so
            # it must not reach the network at all. Conditionally-safe commands (curl / python /
            # python3) are network-capable even in their "read-only" form — a curl GET is a
            # network read, and a `python -c` can import a network module the marker set does
            # not cover (ftplib / http.client / httpx). Deny them regardless of arg-scoping.
            if ShellMixin._primary_is_network_capable(command):
                return ('REJECTED: Network access (curl/python) is not allowed for system '
                        'agents. Only read-only filesystem/git commands are permitted.')
            # Fail closed: `strict` alone does not guarantee auto-approval — the cd
            # containment check inside evaluate_shell_command_safety can still deny a
            # structurally read-only command (target outside the allowed roots). A system
            # agent has no human in the loop, so REJECT here instead of prompting:
            # request_user_approval would block until timeout and, on the Security guard,
            # spawn a nested security check that deadlocks against the check in progress.
            if not is_safe:
                return RESTRICTED_OUTSIDE_MSG

        # BUG_0425: dry-run returns the command-echo preview AFTER the restricted-agent
        # security rejection (security still enforced) but BEFORE the approval gate and before
        # any execution — no process is spawned.
        if dry_run:
            return self._shell_dry_run_preview(command, resolved_cwd, redirect_targets)

        if is_safe:
            approved = True
            reason = 'Auto-approved: safe read-only filesystem operation'
            justification_text = reason
        else:
            description = (
                f"⚠️ **SECURITY WARNING**: This is a host shell command. It can potentially bypass folder restrictions!\n\n"
                f"**CWD**: {resolved_cwd}\n"
                f"**Execute Shell Command**:\n```bash\n{command}\n```\n**Justification**: {justification}")

            # BUG_0667 (Fix 3'): when the ONLY reason this structurally-safe command
            # prompted is a refusal-shaped justification, say so — otherwise the caller
            # sees a `git status`-style command suddenly asking for approval with no
            # explanation and cannot tell it was the negation heuristic that demoted it.
            if justification_refuses:
                description += ('\n\n⛔ Denied auto-approval: your justification appears to '
                                'refuse this action — confirm manually.')

            # §4.2: when the prompt is caused by a redirect, tell the user WHY — the
            # plain description gives no way to tell why a `git diff` needed approval.
            # The static scan is reused via the precomputed targets above; the filesystem
            # resolve repeats here only on the prompt path (about to block on human input),
            # which is acceptable, and surfaces the SPECIFIC condition the resolver tripped
            # (overwrite vs outside-root).
            if redirect_targets:
                _, _, _why = self._resolve_shell_redirect_targets(redirect_targets, resolved_cwd)
                if _why:
                    description += f"\n\nWhy this prompted: {_why}"

            from agent_cascade import settings
            approved, reason = self.request_user_approval(
                agent_name=agent_name,
                tool_name='shell_cmd',
                tool_args={
                    'command': command,
                    'justification': justification,
                    'cwd': cwd,
                    'execution_mode': execution_mode,
                    'timeout': effective_timeout,
                },
                description=description,
                # BUG_0425: surface the command-echo on the approval when the preview flag is on
                # (else '' → unchanged). Shell previews are deliberately NOT auto-confirmed.
                preview=(description if settings.TOOL_PREVIEW_ATTACHED_TO_APPROVAL else ''),
                # Batch guard hints → PendingApproval (read back by the advisor via
                # _get_approval_kv_batch_hints). NOT the last guard → defer the restore; NOT the
                # first guard → an earlier guard already saved → skip the save. Both default False
                # on a single/non-batched guard so today's full save/restore is unchanged (plan §3.2.5).
                kv_skip_save=not guard_is_first,
                kv_defer_restore=not guard_is_last,
            )

            if not approved:
                return f"REJECTED: {reason}"
            justification_text = reason

        # BUG_0603: sentinels so the catch-all except below can report exit code,
        # captured output and the budget even when the exception fires before the
        # real assignments (e.g. before_execute raising, or a Popen spawn failure).
        proc = None
        stdout_chunks: List[str] = []
        stderr_chunks: List[str] = []

        try:
            # ── Pre-execution hook (safe mode): runs only after approval, before spawn. ──
            # First statement inside this try so any exception it raises is caught by the
            # handler at the bottom (which returns an ERROR: string) — the caller's own
            # try/finally then still restores KV. Never runs on the rejection path above.
            if before_execute is not None:
                before_execute()

            # ── Platform-specific setup ──────────────────────────────
            original_command = command  # keep for multi-line detection hint
            # BUG_0139: build_shell_env() sets Windows UTF-8 handling and disables
            # git auto-gc so a background "geometric repack" cannot stall the command.
            env = build_shell_env()
            if ON_WINDOWS:
                command, creationflags = self._configure_windows_utf8(command)
            else:
                creationflags = 0

            exec_start = time.time()  # Local elapsed timing (sync mode has no task record)

            proc = subprocess.Popen(
                command,
                cwd=str(resolved_cwd),
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                creationflags=creationflags,
                start_new_session=True,
                env=env,
            )

            # Use threaded pipe reading to prevent output loss on timeout/hang.
            stdout_chunks: List[str] = []
            stderr_chunks: List[str] = []
            drain_errors: List[Exception] = []

            t_out = threading.Thread(target=drain_pipe_chunks,
                                     args=(proc.stdout, stdout_chunks, drain_errors),
                                     daemon=True,
                                     name='shell_stdout_reader')
            t_err = threading.Thread(target=drain_pipe_chunks,
                                     args=(proc.stderr, stderr_chunks, drain_errors),
                                     daemon=True,
                                     name='shell_stderr_reader')
            t_out.start()
            t_err.start()

            # Wait for the process within the timeout window while a watcher polls
            # for user Stop. A sync command blocks in wait() for its whole timeout,
            # so without the watcher a stopped run keeps burning the machine and
            # later delivers a stale result into the next turn (BUG_0285).
            cancelled = threading.Event()
            watcher_done = threading.Event()
            stop_watcher = None
            if SHELL_STOP_POLL_INTERVAL > 0:
                stop_poll = SHELL_STOP_POLL_INTERVAL
                pool_ref = getattr(self, 'agent_pool', None)
                run_generation = getattr(pool_ref, '_run_generation', None)

                def _watch_user_stop():
                    # Exits as soon as the command finishes (watcher_done) or a
                    # Stop/superseding run generation is observed.
                    while not watcher_done.wait(stop_poll):
                        if _sync_shell_superseded(pool_ref, run_generation):
                            cancelled.set()
                            self._terminate_shell_process(proc, exec_start=exec_start)
                            return

                stop_watcher = threading.Thread(target=_watch_user_stop,
                                                daemon=True,
                                                name='shell_stop_watcher')
                stop_watcher.start()

            # Expose the blocking foreground handle to the pool so a
            # Terminate-tools request can OS-tree-kill it and unblock this proc.wait()
            # immediately (the 60s-sync repro). Keyed by agent_name == instance name.
            # Best-effort and strictly paired: registered right before the blocking wait
            # and unregistered in the finally below, which covers success/timeout/kill.
            _fg_pool = getattr(self, 'agent_pool', None)
            if _fg_pool is not None:
                try:
                    _fg_pool.register_foreground_process(agent_name, proc)
                except Exception as _fg_reg_err:
                    logger.debug(f'[shell_cmd] foreground register failed (non-critical): {_fg_reg_err}')

            try:
                proc.wait(timeout=effective_timeout)
                result_ok = True
            except subprocess.TimeoutExpired:
                result_ok = False
                # The watcher may have killed it a moment ago; never double-kill.
                if not cancelled.is_set():
                    self._terminate_shell_process(proc, exec_start=exec_start)
            finally:
                watcher_done.set()
                if stop_watcher is not None:
                    stop_watcher.join(timeout=SHELL_STOP_POLL_INTERVAL)
                if _fg_pool is not None:
                    try:
                        _fg_pool.unregister_foreground_process(agent_name, proc)
                    except Exception as _fg_unreg_err:
                        logger.debug(f'[shell_cmd] foreground unregister failed (non-critical): {_fg_unreg_err}')

            # Contract: a blocking shell_cmd must not leave orphans. start_new_session made
            # the shell wrapper a session/group leader; once it exits, any detached grandchild
            # survives. Reap it with the same tree-killer used on timeout/Stop, in
            # dead-root-quiet mode. Placed after unregister_foreground_process so the terminate
            # button can no longer be holding this handle. result_ok excludes the timeout branch
            # (already tree-killed); not cancelled excludes the Stop-watcher path.
            if result_ok and not cancelled.is_set():
                self._terminate_shell_process(proc, expect_root_exited=True, exec_start=exec_start)

            # Wait for reader threads to drain remaining pipe buffers.
            t_out.join(timeout=DRAIN_THREAD_JOIN_TIMEOUT)
            t_err.join(timeout=DRAIN_THREAD_JOIN_TIMEOUT)

            if t_out.is_alive() or t_err.is_alive():
                time.sleep(0.1)  # Brief grace period for thread cleanup

            if drain_errors:
                logger.warning(f"Pipe drain errors on PID {proc.pid}: " + '; '.join(str(e) for e in drain_errors))

            stdout: str = ''.join(stdout_chunks)
            stderr: str = ''.join(stderr_chunks)

            # ── Ownership marking for new-file redirects (§4.3) ──────────
            # Bookkeeping, NEVER a failure mode: guarded by its own try/except so an
            # OSError from _own/os.path.exists cannot turn a successful command into
            # "ERROR: Approved but execution failed" (the outer handler at the bottom).
            # Gated on "did not exist before" (new_file_targets were proven absent) +
            # "exists after" (created by this run) — not on exit status, since `git
            # diff > f` can exit non-zero yet still write the file.
            if new_file_targets:
                try:
                    for _owned_path in new_file_targets:
                        if os.path.exists(_owned_path):
                            self._own(_owned_path, agent_name)
                except Exception as _own_err:
                    logger.debug('[shell_cmd] redirect ownership marking failed: %s', _own_err)

            # ── User-Stop cancellation path ─────────────────────────
            # Distinct wording from the timeout message: the command did not
            # exhaust its timeout, the user interrupted it. Partial output is
            # still surfaced so nothing captured before the kill is lost.
            if cancelled.is_set():
                output = ''
                if stdout:
                    output += f"STDOUT (partial):\n{stdout}\n"
                if stderr:
                    output += f"STDERR (partial):\n{stderr}\n"

                elapsed = time.time() - exec_start
                cancel_msg = (f"ERROR: Command cancelled — the user pressed Stop "
                              f"(elapsed {elapsed:.1f}s). "
                              f"All child processes have been forcibly terminated. "
                              f"Command was: `{command[:200]}`.")
                if output.strip():
                    return f"{cancel_msg}\n\n{output}"
                return cancel_msg

            if result_ok:
                output = ''
                if stdout:
                    output += f"STDOUT:\n{stdout}\n"
                if stderr:
                    output += f"STDERR:\n{stderr}\n"

                if proc.returncode == 0:
                    status = 'Command completed successfully.'
                else:
                    status = f"Command exited with return code {proc.returncode}."

                if not output.strip():
                    # Detect multi-line python -c and append a hint on Windows
                    if ON_WINDOWS and self._detect_multiline_python(original_command):
                        output = f"No output produced.\n\n{self._multiline_python_hint()}"
                    else:
                        output = 'No output produced.'

                final_output = truncate_with_spillover(
                    output,
                    char_limit,
                    instance_name=agent_name,
                    tool_name='shell',
                    base_dir=self.base_dir,
                    operation_mode='mid',
                )
                if final_output is not output:
                    status += ' [TRUNCATED]'

                elapsed = time.time() - exec_start
                status += f" (elapsed {elapsed:.1f}s)"

                if is_safe:
                    final_msg = f"AUTO-APPROVED: {status}\n"
                else:
                    final_msg = f"APPROVED: {status}\n"
                    if justification_text:
                        final_msg += f"Security Justification: {justification_text}\n"

                # BUG_0139: a failed background auto-gc can make git exit non-zero
                # even though the primary operation succeeded. Surface the hint next
                # to the error instead of leaving a misleading bare exit code.
                hint = git_autogc_hint_for_output(stdout + stderr) if proc.returncode != 0 else ''
                if hint:
                    return final_msg + f"\n{final_output}\n\n{hint}"
                return final_msg + f"\n{final_output}"

            # ── Timeout path ────────────────────────────────────────
            output = ''
            if stdout:
                output += f"STDOUT (partial):\n{stdout}\n"
            if stderr:
                output += f"STDERR (partial):\n{stderr}\n"

            elapsed = time.time() - exec_start
            timeout_msg = (f"ERROR: Command timed out after {effective_timeout} seconds "
                           f"(elapsed {elapsed:.1f}s). "
                           f"All child processes have been forcibly terminated. "
                           f"Command was: `{command[:200]}`. "
                           f"If the process is expected to take a long time, consider using a background command "
                           f"(e.g. using '&' on linux or 'Start-Job' on windows) or optimizing the task.")

            # Append multi-line python hint if applicable
            if ON_WINDOWS and self._detect_multiline_python(original_command):
                timeout_msg += f"\n\n{self._multiline_python_hint()}"

            # BUG_0139: partial output may already contain git's "geometric repack"
            # failure. The commit/push/fetch often succeeded before auto-gc hung, so
            # tell the agent to check state rather than blindly retrying.
            autogc_hint = git_autogc_hint_for_output(stdout + stderr)
            if autogc_hint:
                timeout_msg += f"\n\n{autogc_hint}"

            if output.strip():
                return f"{timeout_msg}\n\n{output}"
            return timeout_msg

        except Exception as e:
            return (f"ERROR: {self._shell_failure_diagnostic(e, proc, stdout_chunks, stderr_chunks, effective_timeout, command)}")
