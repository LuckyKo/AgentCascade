#!/bin/sh
# Read-only git wrapper for the code_interpreter sandbox (BUG_0682).
#
# Installed at /usr/local/bin/git, ahead of /usr/bin/git on PATH. The sandbox
# has no approval/security guard (only shell_cmd does), so git access there
# must be read-only by construction: an allowlist of read-only subcommands,
# fail-closed. Mutating verbs (commit, push, reset, checkout, add, stash,
# merge, rebase, branch, tag, config, ...) are rejected before exec.
REAL_GIT=/usr/bin/git

case "$1" in
    --version|-v|--help|-h) exec "$REAL_GIT" "$@" ;;
esac

# Find the subcommand: skip known global flags (some take a value).
# Use `for` (not shift): shifting would mutate "$@" and drop -C <dir> from
# the exec below.
subcommand=""
expect_value=0
for arg in "$@"; do
    if [ "$expect_value" -eq 1 ]; then
        expect_value=0
        continue
    fi
    case "$arg" in
        -C|--git-dir|--work-tree|--namespace|--super-prefix|--separate-git-dir|-c|--config)
            expect_value=1 ;;
        --git-dir=*|--work-tree=*|--namespace=*|--super-prefix=*|--separate-git-dir=*|--config=*)
            ;;
        --no-pager|--paginate|--bare|--no-replace-objects|--replace-objects|-P|--literal-pathspecs)
            ;;
        --*) echo "git: global flag '$arg' not allowed in sandbox" >&2; exit 1 ;;
        -*)  echo "git: global flag '$arg' not allowed in sandbox" >&2; exit 1 ;;
        *)   subcommand="$arg"; break ;;
    esac
done

case "$subcommand" in
    status|diff|log|show|rev-parse|ls-files|check-ignore|blame|cat-file|describe|grep|shortlog)
        ;;
    "")
        echo "git: no subcommand given (sandbox git is read-only)" >&2; exit 1 ;;
    *)
        echo "git: '$subcommand' is not allowed in the sandbox (read-only git)" >&2; exit 1 ;;
esac

# GIT_OPTIONAL_LOCKS=0: status/diff never refresh the index (truly read-only).
# PAGER=cat: never spawn a pager.
exec env GIT_OPTIONAL_LOCKS=0 GIT_PAGER=cat PAGER=cat "$REAL_GIT" "$@"
