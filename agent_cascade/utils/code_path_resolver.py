r"""
Code Path Resolver for Code Interpreter Tool

This module provides automatic path translation from Windows host paths (e.g., N:\work\WD\AgentWorkspace)
to Docker container paths (/workspace) in Python code before execution. It uses regex-based
detection to find and replace Windows-style absolute paths within string literals.

Path Mappings are dynamic — set at runtime by the code interpreter when a Docker kernel starts,
based on actual mount configuration. No hardcoded defaults exist.

Example:
    >>> from agent_cascade.utils.code_path_resolver import set_active_mappings, resolve_code_paths
    >>> set_active_mappings({'work_dir': {'host': 'N:/work/WD/AgentWorkspace', 'container': '/workspace'}})
    >>> code = "df = pd.read_csv(r'N:\\\\work\\\\WD\\\\AgentWorkspace\\\\data.csv')"
    >>> resolved_code, count = resolve_code_paths(code)
    >>> count
    1

Author: PathAutoResolver (Fixed by Reviewer)
Date: 2026-06-19
Version: 2.1 - Dynamic path mappings, no hardcoded defaults
"""

from agent_cascade.log import _AppLoggerProxy
import re
from typing import Tuple

_logger = _AppLoggerProxy()

# ============================================================================
# PATH MAPPINGS CONFIGURATION
# ============================================================================

# Module-level active mappings — starts empty; populated by set_active_mappings() at runtime.
_ACTIVE_PATH_MAPPINGS: dict = {}

# Flag to warn only once when resolving paths with no active mappings
_warnings_issued: bool = False


def _clear_warnings():
    """Reset the warnings flag (called internally after mappings are set)."""
    global _warnings_issued
    _warnings_issued = False


def set_active_mappings(host_to_container: dict):
    """Update the active path mappings used by resolve_code_paths().

    Called after a Docker kernel starts, passing the host_to_container dict
    from the kernel's _build_path_mapping() output.

    Parameters
    ----------
    host_to_container : dict
        Mapping of mount key → {'host': str, 'container': str} dicts.
        E.g., {'work_dir': {...}, 'extra_rw_0': {...}}

    Raises
    ------
    ValueError
        If the input dict is empty or missing required keys in entries.
    """
    global _ACTIVE_PATH_MAPPINGS
    if not host_to_container:
        raise ValueError('set_active_mappings called with empty dict — no mounts available')

    new_mappings = {}
    for mount_key, mapping in host_to_container.items():
        if 'host' not in mapping or 'container' not in mapping:
            raise ValueError(f"Mount entry '{mount_key}' missing required keys ('host', 'container'): {mapping}")
        host_path = mapping['host']
        container_path = mapping['container']
        # Normalize host path for consistent matching: forward slashes and no trailing
        # slash, so 'N:\\x' / 'N:/x' / 'N:/x/' are one mapping (BUG_0100).
        normalized_host = _normalize_host_prefix(host_path)

        if not normalized_host:
            _logger.warning(
                "Ignoring mount '%s': host path %r normalizes to an empty prefix.",
                mount_key,
                host_path,
            )
            continue

        if normalized_host in new_mappings:
            _logger.warning(
                "Duplicate normalized host path '%s' from mount keys '%s' and '%s'. "
                'The earlier entry will be overwritten.',
                normalized_host,
                list(new_mappings.keys())[-1],
                mount_key,
            )

        new_mappings[normalized_host] = container_path

    _ACTIVE_PATH_MAPPINGS = new_mappings
    _clear_warnings()


def get_active_mappings() -> dict:
    """Return a copy of the current active path mappings."""
    return dict(_ACTIVE_PATH_MAPPINGS)


def _normalize_host_prefix(host_path: str) -> str:
    """Normalize a host mount path into the form used for prefix matching.

    Forward slashes everywhere (so ``N:\\x`` and ``N:/x`` compare equal) and no
    trailing slash (so ``N:/x`` and ``N:/x/`` collapse to the same mapping).
    """
    return host_path.replace('\\', '/').rstrip('/')


def _resolve_single_path(path: str) -> str:
    r"""Resolve a single Windows path to its Docker container equivalent.

    Uses longest-prefix matching to handle nested directory structures correctly.
    e.g., AgentCascade_unified (longer) matches before AgentWorkspace (shorter).

    A mapping only matches on a **path-segment boundary**: the host prefix must
    cover either the whole path or a complete leading segment. Without that check
    a mapping for ``N:/work/WD/AgentCascade`` also matched the sibling directory
    ``N:/work/WD/AgentCascade-phase7`` and rewrote it to
    ``<container>/-phase7/...`` (BUG_0100). Unmapped siblings are now returned
    unchanged, so the caller sees the real host path in any resulting error.

    Args:
        path: A Windows-style absolute path string

    Returns:
        The resolved Docker container path. If no mapping matches, a
        backslash-leading RELATIVE remainder (e.g. the ``r"\storage\..."`` tail the
        ``_process_string_literal`` regex routes here) is returned with separators
        normalised to forward slashes so it can never concatenate with a mapped
        prefix into a hybrid path that no filesystem resolves (BUG_0630). An
        unmapped drive-letter absolute path stays verbatim so the caller still sees
        the real host path in any error (BUG_0100).

    Examples (after set_active_mappings is called):
        >>> set_active_mappings({'work_dir': {'host': 'N:/work/WD/AgentWorkspace', 'container': '/workspace'}})
        >>> _resolve_single_path(r"N:\work\WD\AgentWorkspace\data.csv")
        '/workspace/data.csv'
        >>> _resolve_single_path(r"\storage\session_snapshot.cpp")
        '/storage/session_snapshot.cpp'
    """
    # Normalize to forward slashes for consistent matching
    normalized = path.replace('\\', '/')

    # Sort by length descending so longer (more specific) prefixes match first
    sorted_mappings = sorted(_ACTIVE_PATH_MAPPINGS.items(), key=lambda x: len(x[0]), reverse=True)

    for host_prefix, container_prefix in sorted_mappings:
        normalized_host = _normalize_host_prefix(host_prefix)
        if not normalized_host:
            # Defensive: an empty prefix would match every path.
            continue

        if normalized == normalized_host:
            return container_prefix

        # Require a segment boundary after the prefix (BUG_0100).
        if not normalized.startswith(normalized_host + '/'):
            continue

        relative_part = normalized[len(normalized_host) + 1:]
        if relative_part:
            return f"{container_prefix}/{relative_part}"
        # The path is exactly the mount root. Preserve a trailing separator so that
        # callers doing string concatenation (base + "child") keep the boundary
        # (BUG_0228): 'N:/x/' -> '/extra_rw_N/' not '/extra_rw_N'.
        return container_prefix + ('/' if normalized.endswith('/') else '')

    # No mapping found. A backslash-leading RELATIVE remainder (e.g.
    # r"\storage\session_snapshot.cpp", routed here by _process_string_literal's
    # regex) is normalised to forward slashes (BUG_0630): returning it verbatim
    # concatenated it with a mapped prefix into a hybrid path such as
    # '/extra_rw_5/.../program\storage\file.cpp' that no filesystem resolves.
    # Drive-letter absolute paths that matched no mount stay verbatim so the caller
    # still sees the real host path in any error (BUG_0100).
    if path.startswith('\\'):
        return path.replace('\\', '/')
    return path


# ============================================================================
# MAIN PATH RESOLUTION FUNCTION
# ============================================================================


def resolve_code_paths(code_str: str) -> Tuple[str, int]:
    """Resolve Windows host paths to Docker container paths in Python code.

    Scans the code string for string literals containing Windows-style absolute
    paths and replaces them with their Docker container equivalents.

    Handles:
        - Plain strings: "path" or 'path'
        - Raw strings: r"path", R"path"
        - Bytes strings: b"path", B"path"
        - F-strings: f"path", F"path"
        - Combined prefixes: br"path", rf"path", etc.

    Skips:
        - Triple-quoted strings (too complex to handle safely)
        - Paths that are already in container format (/workspace/...)

    Args:
        code_str: Python code as a string

    Returns:
        Tuple[str, int]:
            - Modified code with paths translated
            - Count of paths that were resolved

    Examples:
        >>> code = "df = pd.read_csv(r'N:\\work\\WD\\AgentWorkspace\\data.csv')"
        >>> resolved, count = resolve_code_paths(code)
        >>> count
        1
        >>> '/workspace/data.csv' in resolved
        True

        >>> # Idempotent - running twice gives same result
        >>> resolved2, count2 = resolve_code_paths(resolved)
        >>> count2
        0
        >>> resolved == resolved2
        True
    """
    if not code_str or not isinstance(code_str, str):
        return code_str, 0

    # Warn once (not per-call) if no active mappings are set
    global _warnings_issued
    if not _ACTIVE_PATH_MAPPINGS and not _warnings_issued:
        _logger.warning('resolve_code_paths called with no active path mappings. '
                        'set_active_mappings() has not been called — paths will not be translated.')
        _warnings_issued = True

    total_replaced = 0
    lines = code_str.split('\n')
    resolved_lines = []

    for line in lines:
        # Skip triple-quoted strings (they span multiple lines anyway)
        if '"""' in line or "'''" in line:
            resolved_lines.append(line)
            continue

        new_line, count = _process_single_line(line)
        total_replaced += count
        resolved_lines.append(new_line)

    return '\n'.join(resolved_lines), total_replaced


def _process_single_line(line: str) -> Tuple[str, int]:
    """Process a single line of code to resolve paths in string literals.

    Uses manual parsing instead of complex regex to properly handle:
    - Plain strings (no prefix)
    - Strings with prefixes (r, R, b, B, f, F, br, rf, etc.)
    - Escaped quotes within strings
    - Comments (everything after # is skipped)

    Args:
        line: A single line of Python code

    Returns:
        Tuple[str, int]: Modified line and count of replacements made
    """
    replaced_count = 0
    result = []
    i = 0

    while i < len(line):
        # Handle comments: everything after # outside a string is a comment
        if line[i] == '#':
            # Append the rest of the line as-is (it's a comment)
            result.append(line[i:])
            break

        # Check if we're at the start of a string literal
        # Look for optional prefix followed by quote

        # Skip ahead to find potential string start
        prefix_start = i
        prefix_end = i

        # Collect prefix characters (r, R, b, B, f, F)
        while prefix_end < len(line) and line[prefix_end] in 'rRbBfF':
            prefix_end += 1

        # Check if there's a quote after the prefix
        if prefix_end < len(line) and line[prefix_end] in '"\'':
            prefix = line[prefix_start:prefix_end]
            quote_char = line[prefix_end]
            is_raw = 'r' in prefix.lower()

            # Find the closing quote, handling escapes
            # In raw strings, \" is NOT an escape — the backslash stays
            # and the quote terminates the string.
            # In non-raw strings, \" IS an escape — skip both chars.
            j = prefix_end + 1
            while j < len(line):
                if line[j] == '\\' and not is_raw and j + 1 < len(line):
                    j += 2  # Skip escaped character (only for non-raw strings)
                    continue
                elif line[j] == quote_char:
                    # Found closing quote - extract the full string
                    full_string = line[prefix_start:j + 1]

                    # Process this string to resolve paths
                    new_string, count = _process_string_literal(full_string)
                    replaced_count += count
                    result.append(new_string)

                    i = j + 1
                    break
                else:
                    j += 1
            else:
                # No closing quote found - treat as regular character
                result.append(line[i])
                i += 1
        else:
            # Not a string start, just copy the character
            result.append(line[i])
            i += 1

    return ''.join(result), replaced_count


def _process_string_literal(string_literal: str) -> Tuple[str, int]:
    """Process a single string literal to resolve Windows paths.

    Args:
        string_literal: The full string including prefix and quotes

    Returns:
        Tuple[str, int]: Modified string and count of replacements made
    """
    replaced_count = 0

    # Extract prefix (r, R, b, B, f, F or combinations)
    prefix_match = re.match(r'^([rRbBfF]*)(["\'])', string_literal)

    if not prefix_match:
        return string_literal, 0

    prefix = prefix_match.group(1) or ''
    quote_char = prefix_match.group(2)

    # Extract content between quotes
    content_start = len(prefix) + 1
    remaining = string_literal[content_start:]

    # Find closing quote (should be the last character for a valid string literal)
    if not remaining.endswith(quote_char):
        return string_literal, 0

    content = remaining[:-1]  # Remove closing quote

    # Match Windows absolute paths within the string content
    # Requires backslash or forward slash after drive letter to prevent false matches like "C:foo"
    # The second alternative (BUG_0630) catches backslash-leading RELATIVE paths
    # (e.g. r"\storage\session_snapshot.cpp") so they normalise through
    # _resolve_single_path instead of concatenating with a mapped prefix into a
    # hybrid path. Discriminating rules that keep this from corrupting non-path
    # literals:
    #   - each segment is >=2 chars drawn from the path-plausible set
    #     [A-Za-z0-9_.-], so single-char escape sequences (\n \t \r \b) and
    #     regex metachar tokens (\d+ \w+ \. \b\c) never match;
    #   - (?<!\\) prevents a match starting on the second backslash of a \\ run;
    #   - branch B requires >=2 segments (the '+(?:...)+' tail);
    #   - branch C (BUG_0708) closes the single-segment gap (r"\styles.css") but
    #     only when the lone segment carries a ".ext" (>=2 alnum chars), a shape
    #     a Python escape prefix cannot form ("\subdir" ~ \s+ubdir, "\README" ~
    #     \r+EADM). This catches the reported open(base + r"\file.ext") class
    #     without the ticket's '+->*' relaxation, which corrupted \nfoo and x\ty.
    # Known out-of-scope limitations (pre-existing, no container semantics): UNC
    # \\server\share paths, a trailing separator (r"\dir\"), relative paths whose
    # segments are single characters (r"\a\b" — rejected by {2,} to keep regex
    # escapes out), and segments containing spaces or non-ASCII names. Also out of
    # scope: BARE single-segment remainders WITHOUT an extension (r"\subdir",
    # r"\README") — no purely lexical rule separates them from an escape char glued
    # to literal text, so matching them is not safely expressible.
    # Shared residual accepted as status quo (branches B and C alike): an escape
    # char glued to a token that already spells "<seg>.<ext>" (a\nfoo.log; branch B
    # already rewrites the equivalent a\nsubdir\file.py). Closing it needs a
    # semantic check the resolver deliberately does not perform.
    windows_path_pattern = re.compile(
        r'[A-Za-z]:[\\/][^\r\n\'"]*'
        r'|(?<!\\)\\[A-Za-z0-9_.-]{2,}(?:\\[A-Za-z0-9_.-]{2,})+'
        r'|(?<!\\)\\[A-Za-z0-9_.-]{2,}\.[A-Za-z0-9]{2,}'
    )

    def replace_single_path(path_match):
        nonlocal replaced_count

        matched_path = path_match.group(0)

        # Skip if it's already a container path (starts with /)
        if matched_path.startswith('/'):
            return matched_path

        resolved_path = _resolve_single_path(matched_path)

        # Only count if actually changed and was a Windows-style path
        if resolved_path != matched_path:
            replaced_count += 1

        return resolved_path

    new_content = windows_path_pattern.sub(replace_single_path, content)

    # Reconstruct the string with original prefix and quotes
    return f"{prefix}{quote_char}{new_content}{quote_char}", replaced_count


# ============================================================================
# FEEDBACK NOTIFICATION
# ============================================================================


def build_path_resolution_notice(count: int) -> str:
    """Build a feedback message indicating how many paths were auto-resolved.

    Args:
        count: Number of paths that were resolved

    Returns:
        Formatted string for display, empty if count is 0

    Examples:
        >>> build_path_resolution_notice(0)
        ''

        >>> build_path_resolution_notice(1)
        '[SYSTEM] 1 path(s) auto-resolved before execution. If this interfered with your intended code, please use fix_paths=false'

        >>> build_path_resolution_notice(5)
        '[SYSTEM] 5 path(s) auto-resolved before execution. If this interfered with your intended code, please use fix_paths=false'
    """
    if count <= 0:
        return ''

    return f"[SYSTEM] {count} path(s) auto-resolved before execution. If this interfered with your intended code, please use fix_paths=false"


# Branch-A (drive-shaped) fragment of ``windows_path_pattern`` above, reused ONLY
# by ``build_upfront_fix_paths_notice`` to label which rewritten literals were
# drive-shaped. It is never a fire condition (that is the resolver's own count).
_DRIVE_LITERAL_RE = re.compile(r'[A-Za-z]:[\\/][^\r\n\'"]*')


def build_upfront_fix_paths_notice(code: str, resolved_code: str, count: int) -> str:
    r"""Build a PRE-execution notice when ``fix_paths`` is going to rewrite literals.

    Mirrors ``build_path_resolution_notice`` but is meant to be emitted BEFORE the
    run, as a tool-result preamble, so a path resolver / test harness whose
    drive-shaped literal is silently rewritten sees the signal *before* it mistakes
    the rewrite for a bug in its own code.

    The fire condition is the rewrite predicate itself — ``count > 0`` — the same
    value ``resolve_code_paths`` returns and ``build_path_resolution_notice``
    consumes. It is deliberately NOT a standalone drive-shaped scan: such a scan
    false-fires on unmapped drive siblings / comments / triple-quote lines (regex
    hit, no rewrite) and misses branch B/C (rewritten, not drive-shaped).

    Args:
        code: The submitted source, before path resolution.
        resolved_code: ``resolve_code_paths``'s output for ``code``. Compared
            line-by-line to find the literals that actually changed.
        count: ``resolve_code_paths``'s rewrite count (the fire condition).

    Returns:
        A one-line notice, or ``''`` when no rewrite will happen (``count <= 0``).
        Only the ORIGINAL host literals are listed — never the resolved container
        paths, which would self-trigger the BUG_0054 artifact check downstream.

    Note:
        The ``drive-shaped:`` list is a labeling aid, not a guarantee: on a single
        line rewritten by branch B/C, a co-located *unmapped* drive literal on that
        same line may be named. The count is always authoritative; only the label
        can be approximate.

    Examples:
        >>> build_upfront_fix_paths_notice("x = 1 + 2", "x = 1 + 2", 0)
        ''
    """
    if count <= 0:
        return ''

    # Collect the ORIGINAL host literals from the lines that actually changed.
    # resolve_code_paths preserves line count (splits/joins on '\n' with no
    # adds/removes), so zip() pairs each submitted line with its resolved twin.
    drive_literals = []
    for original, resolved in zip(code.split('\n'), resolved_code.split('\n')):
        if original == resolved:
            continue
        for match in _DRIVE_LITERAL_RE.finditer(original):
            literal = match.group(0)
            if literal not in drive_literals:
                drive_literals.append(literal)

    if drive_literals:
        head = drive_literals[:3]
        tail = f' …+{len(drive_literals) - 3} more' if len(drive_literals) > 3 else ''
        listed = ', '.join(head) + tail
        return (
            f'[fix_paths notice] {count} Windows path literal(s) in your submitted '
            f'code will be auto-rewritten to container paths before execution '
            f'(drive-shaped: {listed}). Set fix_paths=false if these literals are '
            f'load-bearing (path resolvers / test harnesses).'
        )

    # Rewritten, but not one changed literal is drive-shaped (branch B/C
    # separator-normalise only) — do not mislabel them as drive-shaped.
    return (
        f'[fix_paths notice] {count} path literal(s) in your submitted code will be '
        f'auto-rewritten to container paths before execution. Set fix_paths=false if '
        f'these literals are load-bearing.'
    )


# ============================================================================
# EXPORTS
# ============================================================================

__all__ = [
    'resolve_code_paths',
    'build_path_resolution_notice',
    'build_upfront_fix_paths_notice',
    'set_active_mappings',
    'get_active_mappings',
]
