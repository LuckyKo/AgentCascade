import atexit
from agent_cascade.log import _AppLoggerProxy
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import urlsplit

logger = _AppLoggerProxy()
import io
import json

import jsonschema
import requests
from PIL import Image

from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.tools.schema_common import (
    JUSTIFICATION_PROP,
    PATH_PROP,
    STRING_OR_STRING_ARRAY,
    tool_params,
)
from agent_cascade.settings import (DEFAULT_READ_FILE_MAX_CHARS, DEFAULT_READ_FILE_MAX_LINES,
                                    DEFAULT_TOOL_RESULT_MAX_CHARS, DEFAULT_WILD_READ_TRUNCATION_CHARS,
                                    IMAGE_MAX_SHORT_SIDE)
from agent_cascade import settings as _ac_settings
from agent_cascade.tool_utils import set_truncation_hints
from agent_cascade.tools.base import BaseTool, register_tool
from agent_cascade.exceptions import ToolArgumentValidationError
from agent_cascade.utils.media_utils import (MediaStorageError, is_under_media_root, save_image_to_media,
                                              save_media_to_media)
from agent_cascade.utils.utils import (_HTTP_FETCH_HEADERS, _HTTP_FETCH_TIMEOUT, MAX_DATA_URL_SIZE,
                                       encode_audio_as_base64, encode_image_as_base64, encode_video_as_base64,
                                       is_http_url, json_loads)


# BUG_0425: advertised ONLY when settings.TOOL_DRY_RUN_ENABLED is on (see the
# advertisement block near the end of this module), so with the flag OFF (default)
# the dry_run key never enters any tool schema and the default call paths are
# byte-identical to before.
_DRY_RUN_DESC = ('When true, preview the concrete effect (diff / affected files / sizes) WITHOUT '
                 'changing anything. No mutation, no backup, no approval. Requires '
                 'TOOL_DRY_RUN_ENABLED to be advertised.')


def _is_temp_file(p) -> bool:
    """True if p points under the system tempdir.

    Used by view_image cleanup so a persistent media file is never unlinked, even
    if a future source ever pointed temp_png/crop_tmp at a non-temp location.
    """
    return str(p).startswith(tempfile.gettempdir())


class PathResolutionMixin:
    """Mixin providing _resolve_path() for all file-op tool classes."""

    def _resolve_path(self, path: str, mode: str = 'ro') -> Path:
        from agent_cascade.utils.tool_path_resolver import resolve_tool_path
        return resolve_tool_path(path, mode=mode, agent_pool=self.agent_pool)


# --- Module-level cairosvg DLL state (Windows only) --------------------------- #
_cairosvg_dll_handles: list = []  # handles returned by os.add_dll_directory()
_cairosvg_setup_done: bool = False  # ensures DLL setup runs exactly once


def _cleanup_cairosvg_dll_handles():
    """Close all DLL directory handles registered for cairosvg atexit."""
    for handle in _cairosvg_dll_handles:
        try:
            handle.close()
        except Exception:
            pass
    _cairosvg_dll_handles.clear()


atexit.register(_cleanup_cairosvg_dll_handles)

_gtk_common_paths = [
    os.environ.get('GTK_LIBS', ''),
    os.environ.get('CAIROCFFI_DLL_DIRECTORIES', ''),
    r'C:\Program Files\GTK3-Runtime Win64\bin',
    r'D:\Program Files\GTK3-Runtime Win64\bin',
    r'C:\Program Files (x86)\GTK3-Runtime Win64\bin',
]

# --- read_file constants ----------------------------------------------------- #
DEFAULT_READ_LINES = DEFAULT_READ_FILE_MAX_LINES  # From settings (default: 150)
MAX_LINE_LIMIT_EXPLICIT = 100000  # Max lines when user explicitly sets a limit
HEX_DUMP_BYTES = 1024  # Bytes to show in hex view for binary files
MAX_SINGLE_LINE_CHARS = 100_000  # Per-line memory guard: truncate pathological lines >100KB

# list_dir default output truncation limit (chars) before spillover is applied.
DEFAULT_LIST_DIR_CHAR_LIMIT = 3000

# Upper bound on an explicit max_entries request. Without it, an explicit request
# relaxes the char limit (see ListDir.call) and would be bounded only by whatever
# number the caller passes. This keeps that entry-count ceiling finite.
MAX_LIST_DIR_ENTRIES = 10000


def _is_binary_file(path: Path) -> bool:
    """Check if a file is binary by reading its first 1 KiB and looking for null bytes."""
    try:
        with open(path, 'rb') as f:
            chunk = f.read(1024)
        # Empty files are not binary
        if not chunk:
            return False
        # Check for null bytes (strong indicator of binary content)
        return b'\x00' in chunk
    except OSError:
        return False


def _format_hex_dump(data: bytes) -> str:
    """Create a hex dump with ASCII column, similar to `hexdump -C`."""
    lines: list[str] = []
    for i in range(0, len(data), 16):
        chunk = data[i:i + 16]
        hex_part = ' '.join(f'{b:02x}' for b in chunk)
        # Pad to fixed width (47 chars for 16 bytes: 3*16+15 spaces)
        hex_part = hex_part.ljust(47)
        ascii_part = ''.join(chr(b) if 32 <= b < 127 else '.' for b in chunk)
        lines.append(f'{i:08x}  {hex_part}  |{ascii_part}|')
    return '\n'.join(lines)


@register_tool('read_file', allow_overwrite=True)
class ReadFile(BaseTool, PathResolutionMixin):
    """Reads and returns the content of a specified file.

    Text files are read line-by-line with a line cap (default 150 for wild reads,
    up to 100000 when limit is explicit). Wild reads that exceed the high-water mark
    (~2000 chars) are truncated post-hoc with an unbound-read warning. The outer
    safety net in _assemble_tool_result provides a final char-based truncation.
    Binary files display a hex dump of the first 1024 bytes with ASCII representation.
    """

    name = 'read_file'
    description = TOOL_METADATA['read_file']['description']
    parameters = tool_params(
        # BUG_0022: reject unknown keys loudly (e.g. the model's 'offset' habit) instead of
        # silently dropping them and reading from line 1. BaseTool converts the rejection
        # into a friendly "unknown parameter(s) ..." ValueError naming the valid params.
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['read_file']['parameters']['path']
            },
            'start_line': {
                'type': 'integer',
                'description': TOOL_METADATA['read_file']['parameters']['start_line'],
                'default': 1
            },
            'limit': {
                'type': 'integer',
                'description': TOOL_METADATA['read_file']['parameters']['limit']
            },
            'mode': {
                'type': 'string',
                'description': TOOL_METADATA['read_file']['parameters']['mode'],
                'enum': ['numbered', 'raw', 'whitespace'],
                'default': 'numbered'
            }
        },
        required=['path'],
    )

    def __init__(self, cfg: Optional[dict] = None, **kwargs: Any) -> None:
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    # ------------------------------------------------------------------ #
    #  Helper: determine line limit and whether this is a "wild read"     #
    # ------------------------------------------------------------------ #
    def _determine_limits(self, limit: Optional[int]) -> tuple[int, bool]:
        """Return (line_limit, is_wild_read). A WILD read has no explicit limit set by
        the caller; it is bounded by the ``read_file_max_chars`` char budget (whole-line
        truncation, see _read_text_file) instead of the legacy DEFAULT_READ_LINES line cap.

        Priority: explicit limit > -1 (unlimited) > default (no-limit)."""
        if limit == -1:
            return MAX_LINE_LIMIT_EXPLICIT, False
        elif limit is not None:
            return min(int(limit), MAX_LINE_LIMIT_EXPLICIT), False
        else:
            # No-limit (wild) read: line count is NOT capped; the char budget in
            # _read_text_file stops the stream at ~read_file_max_chars.
            return MAX_LINE_LIMIT_EXPLICIT, True

    # ------------------------------------------------------------------ #
    #  Helper: memory-hint read tracking (feature: memory_hint)           #
    # ------------------------------------------------------------------ #
    def _track_memory_read(self, resolved: Path) -> None:
        """Record a lesson read if ``resolved`` is under a .agent_lessons/ vault.

        Best-effort: any failure is swallowed so it never affects the read. Uses the
        current thread-local instance name (set by the engine before each tool call).
        """
        try:
            pool = self.agent_pool
            if pool is None:
                return
            manager = getattr(pool, 'memory_hint_manager', None)
            if manager is None:
                return
            om = getattr(pool, 'operation_manager', None)
            from agent_cascade.memory_hint.vault import discover_vaults, is_under_vault
            vault_roots = discover_vaults(om)
            if not vault_roots:
                return
            hit = is_under_vault(resolved, vault_roots)
            if not hit:
                return
            vault_root, rel_path = hit
            from agent_cascade.operation_manager.path_security import _get_current_instance_name
            inst_name = _get_current_instance_name()
            manager.on_memory_read(inst_name, vault_root, rel_path)
        except Exception:  # noqa: BLE001 — best-effort, never affect the read
            pass

    # ------------------------------------------------------------------ #
    #  Helper: read text file with streaming line-by-line iteration       #
    # ------------------------------------------------------------------ #
    def _read_text_file(
        self,
        path: str,
        resolved: Path,
        start_line: int,
        limit: int,
        is_wild_read: bool = False,
        wild_truncation: int = 0,
        char_threshold: int = DEFAULT_TOOL_RESULT_MAX_CHARS,
        read_char_trip: int = DEFAULT_READ_FILE_MAX_CHARS,
        mode: str = 'numbered',
    ) -> str:
        """Read a text file using streaming line-by-line iteration.

        A no-limit (wild) read is bounded by `read_char_trip` (default ``DEFAULT_READ_FILE_MAX_CHARS``,
        4k): the stream stops once the rendered body reaches that budget, then the body is cut to a
        whole-line boundary (last line kept complete, never chopped mid-line) with a plain [TRUNCATED]
        marker — NEVER the unbound-read warning. A bounded read (explicit ``limit``) is never
        char-truncated here: the requested range wins. -1/0 disables the char default.

        The wild high-water mark (`char_threshold` / `wild_truncation`) is the outer unbound-read
        WARNING path: reachable only when the 4k char default is disabled (otherwise a wild result is
        already cut to <=4k above), so a >char_threshold result is cut to `wild_truncation` and warned.

        Returns formatted content string ready for the user.
        """
        total_lines = 0
        lines_read: list[str] = []
        hit_line_limit = False  # Truncated because we hit the line count limit
        at_eof = False  # read reached end of file
        # No-limit reads stream at most ~this many RENDERED chars so memory is O(window),
        # not O(file). 0 = bounded/explicit read, or the char default is disabled (-1/0).
        wild_char_budget = read_char_trip if (is_wild_read and read_char_trip > 0) else 0
        running_chars = 0

        with open(resolved, 'r', encoding='utf-8', errors='replace') as f:
            for line_num, raw_line in enumerate(f, 1):
                if line_num < start_line:
                    continue
                if len(lines_read) >= limit:
                    # We've read enough lines — peek ahead to see if there's more
                    extra = f.readline()
                    if extra:
                        hit_line_limit = True
                        # Count remaining lines for accurate total (+1 for the peeked line)
                        total_lines = line_num + 1 + sum(1 for _ in f)
                    else:
                        total_lines = line_num  # EOF: line_num is the file's last line
                        at_eof = True
                    break

                stripped = raw_line.rstrip('\n\r')
                if mode == 'raw':
                    formatted = stripped + '\n'
                elif mode == 'whitespace':
                    # Reveal invisible whitespace: tab -> \t, trailing space -> ·.
                    # (CRLF is normalised away by the text-mode read, so it is not revealed;
                    # these markers are a debug aid, not a faithful byte dump.)
                    body = stripped.replace('\t', '\\t')
                    core = body.rstrip(' ')
                    body = core + '·' * (len(body) - len(core))
                    formatted = f"{line_num}:{body}\n"
                else:
                    formatted = f"{line_num}:{stripped}\n"

                # Per-line memory guard: truncate pathological lines (>100KB)
                if len(formatted) > MAX_SINGLE_LINE_CHARS:
                    formatted = formatted[:MAX_SINGLE_LINE_CHARS] + ' ... [LINE TRUNCATED]\n'

                lines_read.append(formatted)
                running_chars += len(formatted)
                total_lines = line_num

                # No-limit char budget: stop streaming once the window is filled so a huge file
                # is never fully materialized; whole-line trim happens in the post-pass below.
                if wild_char_budget and running_chars >= wild_char_budget:
                    extra = f.readline()
                    if extra:
                        hit_line_limit = True  # more lines remain -> pagination footer below
                        total_lines = line_num + 1 + sum(1 for _ in f)
                    else:
                        total_lines = line_num
                        at_eof = True
                    break
            else:
                # File ended before any line limit / char budget was reached.
                if lines_read:
                    at_eof = True

        # Count actual file lines to distinguish empty file from out-of-range start_line
        if not lines_read and total_lines == 0:
            with open(resolved, 'r', encoding='utf-8', errors='replace') as f:
                total_lines = sum(1 for _ in f)

        content = ''.join(lines_read)

        displayed_lines = len(lines_read)

        # No-limit 4k char default: trim the accumulated window to a whole-line boundary below
        # read_char_trip so the body ALWAYS ends on a complete line (never a half line). A single
        # line longer than the budget is kept whole. Fires for no-limit reads ONLY — a bounded read
        # keeps its requested range. Disabled when read_char_trip <= 0. Flag a plain [TRUNCATED].
        read_char_truncated = False
        if is_wild_read and read_char_trip > 0 and len(content) > read_char_trip:
            before_len = len(content)
            cut_pos = content.rfind('\n', 0, read_char_trip)
            if cut_pos > 0:
                content = content[:cut_pos]  # exclude the newline -> whole lines only
            else:
                first_nl = content.find('\n')
                if first_nl > 0:
                    content = content[:first_nl]  # first line longer than budget: keep it whole
            if len(content) < before_len:
                read_char_truncated = True
                displayed_lines = max(1, content.count('\n') + (0 if content.endswith('\n') else 1))

        # Wild read high-water mark: the unbound-read WARNING path. Only reachable when the 4k char
        # default is disabled (a >char_threshold read is otherwise already cut to <=4k above), so this
        # block cuts any remaining >char_threshold (25k) result to wild_truncation and emits the warning.
        wild_truncated = False
        if (is_wild_read and wild_truncation > 0 and char_threshold > 0 and len(content) > char_threshold):
            # Cut at the line boundary closest to (and below) the threshold.
            cut_pos = content.rfind('\n', 0, wild_truncation)
            if cut_pos > 0:
                content = content[:cut_pos]  # exclude the newline -> whole lines only
            else:
                # No newline before the threshold (single very long line): hard-cut.
                content = content[:wild_truncation] + ' ...\n'
            wild_truncated = True
            # Count displayed lines (the last line has no trailing newline after the cut).
            displayed_lines = content.count('\n') + (0 if content.endswith('\n') else 1)
            displayed_lines = max(1, displayed_lines)

        if not lines_read:
            if total_lines == 0:
                file_size = resolved.stat().st_size if resolved.exists() else 0
                return f"OK: Read {path} (0 lines, {file_size} B)"
            else:
                return f"ERROR: start_line {start_line} exceeds file length ({total_lines} lines)"

        actual_end = start_line + displayed_lines - 1

        # m1: Encoding warning via replacement character U+FFFD count
        repl_count = content.count('\ufffd')
        encoding_note = f" [encoding: utf-8 with {repl_count} replacement(s)]" if repl_count > 0 else ''

        # File size for text files (inline formatting, no external deps)
        try:
            file_size_bytes = resolved.stat().st_size
            if file_size_bytes < 1024:
                file_size_str = f"{file_size_bytes} B"
            elif file_size_bytes < 1024 * 1024:
                file_size_str = f"{file_size_bytes / 1024:.1f} KB"
            else:
                file_size_str = f"{file_size_bytes / (1024 * 1024):.1f} MB"
        except OSError:
            file_size_str = '?'

        eof_marker = ' (EOF)' if at_eof else ''
        header = f"OK: Read {path} lines {start_line}-{actual_end}/{total_lines}{eof_marker} (text, {file_size_str}){encoding_note}"

        truncated_msg = ''
        if wild_truncated:
            header += ' [TRUNCATION WARNING: Unbound read detected!]'
            truncated_msg = (f"\n\n[SYSTEM]: Content exceeded the "
                             f"{char_threshold}-char high-water mark and was truncated to "
                             f"{wild_truncation} chars. "
                             f"Use start_line/limit for targeted reads."
                             f"\n→ continue at start_line={actual_end + 1}")
        elif hit_line_limit or read_char_truncated:
            header += ' [TRUNCATED]'
            # m2: Compact pagination footer
            truncated_msg = f"\n→ continue at start_line={actual_end + 1}"

        # Set truncation hints so the outer safety-net footer reports file line counts
        # instead of rendered-output line counts (which include header + code fences).
        set_truncation_hints(total_lines=total_lines, shown_lines=displayed_lines)

        return f"{header}\n```\n{content}```{truncated_msg}"

    # ------------------------------------------------------------------ #
    #  Helper: read binary file and return hex dump view
    # ------------------------------------------------------------------ #
    def _read_binary_file(self, path: str, resolved: Path) -> str:
        """Read a binary file and return a hex dump of the first HEX_DUMP_BYTES bytes."""
        try:
            file_size = resolved.stat().st_size
        except OSError:
            file_size = 0

        with open(resolved, 'rb') as f:
            data = f.read(HEX_DUMP_BYTES)

        if not data:
            return f"OK: Read {path} (binary, 0 B)"

        hex_view = _format_hex_dump(data)

        # Inline size formatting consistent with text files
        if file_size < 1024:
            size_str = f"{file_size} B"
        elif file_size < 1024 * 1024:
            size_str = f"{file_size / 1024:.1f} KB"
        else:
            size_str = f"{file_size / (1024 * 1024):.1f} MB"

        return (
            f"OK: Read {path} (binary, {size_str}) showing first {len(data)} bytes as hex dump\n```\n{hex_view}\n```")

    # ------------------------------------------------------------------ #
    #  Helper: resolve negative/zero start_line against total lines       #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolve_start_line(start_line: int, total_lines: int) -> int:
        """Convert a possibly-negative start_line to a valid 1-based line number.

        Mirrors ReIndent's negative-index handling (see operation_manager.py ~1927):
        - Positive: 1 = first line, 2 = second, etc. Clamped to [1, total_lines].
        - Zero or negative: converted like Python list indexing (-1 = last, -3 = third-to-last).
          If the result is <= 0 (e.g., start_line=-100 on a 5-line file), clamped to 1.
        """
        if start_line <= 0:
            # 0 → last line; negative counts from end (-1=last, -2=second-to-last)
            offset_from_end = min(max(1, -start_line), total_lines)
            resolved = total_lines - offset_from_end + 1
            return max(1, resolved)
        return min(start_line, total_lines)

    # ------------------------------------------------------------------ #
    #  Main call()                                                        #
    # ------------------------------------------------------------------ #
    def pre_validate_args(self, params):
        # BUG_0022 Layer 2 (defence in depth): models habitually send the line offset as
        # 'offset'. The schema above rejects unknown keys loudly; this narrow alias makes
        # the common case succeed on the first retry. It must run BEFORE validation, which
        # is why it operates on the raw params — no other wrong key has been observed, so
        # do not extend the allowlist speculatively. The coercion works on a copy: the
        # production path hands us a fresh dict (ToolDispatcher deep-copies args), but
        # direct callers may pass their own, and we must never mutate it.
        if isinstance(params, str):
            try:
                params = json_loads(params)
            except Exception:
                params = None
            if not isinstance(params, dict):
                # Unparseable/non-dict input becomes {} so that _verify_json_format_args
                # reports the missing 'path' as a normal tool error.
                params = {}
        if 'offset' in params and 'start_line' not in params:
            try:
                coerced = int(params['offset'])
            except (TypeError, ValueError):
                raise ToolArgumentValidationError(
                    f"'offset' must be an integer, got: {params['offset']!r}",
                    tool_name=self.name, reason='type_mismatch',
                )
            params = dict(params)
            del params['offset']
            params['start_line'] = coerced
            logger.info("read_file: coerced alias 'offset' -> 'start_line'=%s", coerced)
        return params

    def call(self, params: Union[str, dict], **kwargs: Any) -> str:
        try:
            params = self.validate_args(params)
        except ValueError as e:
            # BUG_0022 Layer 2: the schema rejects unknown keys (additionalProperties:false);
            # convert to a returned ERROR string so the model sees it as a normal tool result
            # and can retry with the correct key, instead of a crash line.
            return f"ERROR: {e}"

        path = params.get('path')
        if not path:
            return "ERROR: Missing 'path' parameter. Please provide a file path."

        # Validate start_line type (Fix #7)
        raw_start = params.get('start_line', 1)
        try:
            raw_start = int(raw_start)
        except (TypeError, ValueError):
            return f"ERROR: 'start_line' must be an integer, got: {raw_start!r}"

        limit = params.get('limit')

        # mode: 'numbered' (default, NNN: prefix), 'raw' (verbatim, no prefix),
        # or 'whitespace' (reveal tabs as \t, trailing spaces as ·).
        # The schema enum enforces the value set; an invalid value is rejected by schema
        # validation (a raw jsonschema ValidationError, like every other tool's enum param).
        mode = params.get('mode', 'numbered')

        # Wild-read truncation uses two distinct values:
        #   - char_threshold (trip threshold): tool_result_max_chars (~6k, BUG_0189) — the high-water mark.
        #   - wild_truncation (cut point): wild_read_truncation_chars (~2k).
        wild_truncation = DEFAULT_WILD_READ_TRUNCATION_CHARS
        char_threshold = DEFAULT_TOOL_RESULT_MAX_CHARS
        # read_file no-limit char default (env + per-pool llm_cfg override). -1/0 disables.
        read_char_trip = DEFAULT_READ_FILE_MAX_CHARS
        if self.agent_pool is not None:
            _cfg = getattr(self.agent_pool, 'llm_cfg', {}) or {}
            wild_truncation = _cfg.get('wild_read_truncation_chars', wild_truncation)
            char_threshold = _cfg.get('tool_result_max_chars', char_threshold)
            read_char_trip = _cfg.get('read_file_max_chars', read_char_trip)

        # Determine line limit and whether this is a "wild read" (no explicit limit)
        limit, is_wild_read = self._determine_limits(limit)

        try:
            # Resolve path using the same mechanism as all other file-op tools
            resolved = self._resolve_path(path)

            if not resolved.exists():
                return f"ERROR: File not found: {path}"

            # Check it's actually a file (not a directory or special file)
            if not resolved.is_file():
                return f"Not a regular file: {path}"

            # Check for binary content
            if _is_binary_file(resolved):
                return self._read_binary_file(path, resolved)

            # ── Memory-hint read tracking (feature: memory_hint, plan §2.2) ──
            # If this file is a lesson under a .agent_lessons/ vault, record the read so
            # the hint dedup set + stats sidecar stay in sync. Best-effort; never affects
            # the read itself. Runs after all guards pass (resolved path known, is_file).
            self._track_memory_read(resolved)

            # Resolve negative/zero start_line against total file length
            if raw_start <= 0:
                with open(resolved, 'r', encoding='utf-8', errors='replace') as f:
                    total = sum(1 for _ in f)
                start_line = self._resolve_start_line(raw_start, total)
            else:
                # Clamp positive start_line to a reasonable max (we'll refine after reading)
                start_line = raw_start

            return self._read_text_file(
                path=path,
                resolved=resolved,
                start_line=start_line,
                limit=limit,
                is_wild_read=is_wild_read,
                wild_truncation=wild_truncation,
                char_threshold=char_threshold,
                read_char_trip=read_char_trip,
                mode=mode,
            )

        except ValueError as e:
            # Path resolution errors (outside allowed directories)
            return f"ERROR: Path error for '{path}' — {e}"
        except PermissionError as e:
            return f"ERROR: Permission denied reading '{path}' — {e}"
        except OSError as e:
            # Catches FileNotFoundError, IOError, etc. — merged handler (Fix #6)
            return f"ERROR: OS error reading '{path}' — {e}"
        except Exception as e:
            logger.exception(f"Unexpected error reading file '{path}'")
            return f"ERROR: Reading file — {str(e)}"


@register_tool('view_image', allow_overwrite=True)
class ViewImage(BaseTool, PathResolutionMixin):
    """View an image file from the workspace or capture screen/window content.

    Supports optional crop_region parameter ("x,y,w,h") for viewing a specific
    area of large images in more detail. The caption includes original image
    dimensions so the LLM can plan further crops.
    """

    IMAGE_EXTENSIONS = {
        '.png',
        '.jpg',
        '.jpeg',
        '.gif',
        '.webp',
        '.bmp',
        '.svg',
        '.tiff',
        '.tif',
        '.ico',
        '.avif',
        '.heic',
        '.heif',
    }

    name = 'view_image'
    description = TOOL_METADATA['view_image']['description']
    parameters = tool_params(
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['view_image']['parameters']['path']
            },
            'crop_region': {
                'type': 'string',
                'description': TOOL_METADATA['view_image']['parameters']['crop_region']
            }
        },
        required=['path'],
    )

    def __init__(self, cfg: Optional[dict] = None, **kwargs: Any) -> None:
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')

    # ------------------------------------------------------------------ #
    #  SVG → PNG conversion helpers                                       #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _setup_cairosvg_dll_dirs():
        """On Windows, register DLL directories so cairosvg's native libs can load.

        Runs exactly once (guarded by the module-level _cairosvg_setup_done flag).
        All os.add_dll_directory() handles are stored and closed atexit.
        """
        global _cairosvg_setup_done
        if _cairosvg_setup_done or sys.platform != 'win32':
            return

        for p in _gtk_common_paths:
            if not isinstance(p, str):
                continue
            p = p.strip()
            if not p or not os.path.isdir(p):
                continue
            try:
                handle = os.add_dll_directory(p)
                _cairosvg_dll_handles.append(handle)
            except OSError:
                pass  # already registered

        _cairosvg_setup_done = True

    @staticmethod
    def _convert_svg_to_png(svg_path: Path) -> Path:
        """
        Convert an SVG file to PNG using cairosvg.

        Returns a Path pointing to the temp PNG file. Cleaned up by the caller
        after serving.
        """
        # Ensure DLL dirs are registered (Windows-only, no-op on Linux/macOS)
        ViewImage._setup_cairosvg_dll_dirs()

        try:
            import cairosvg
        except ImportError:
            raise ImportError('cairosvg is required for SVG viewing. Install it with: pip install cairosvg')
        except OSError as exc:
            # Cairosvg may fail on Windows if GTK3 runtime is missing
            raise OSError(f"cairosvg native library error: {exc}. "
                          'On Windows you may need GTK3 runtime. '
                          'Install from: https://github.com/tschoonj/GTK3-Runtime-for-Windows/releases '
                          'or set the GTK_LIBS environment variable.')

        # Read SVG, convert to PNG bytes
        svg_bytes = svg_path.read_bytes()
        png_data = cairosvg.svg2png(bytestring=svg_bytes)

        # Write to a temp file so the existing image-serving pipeline can use it
        tmp_fd, tmp_png_path = tempfile.mkstemp(suffix='.png', prefix='svg_view_')
        os.close(tmp_fd)
        with open(tmp_png_path, 'wb') as f:
            f.write(png_data)

        return Path(tmp_png_path)

    # ------------------------------------------------------------------ #
    #  Helper: save capture PNG to temp file                              #
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    #  Main call()                                                        #
    # ------------------------------------------------------------------ #

    def call(self, params: str, **kwargs):
        from agent_cascade.llm.schema import ContentItem
        from agent_cascade.tools.custom import screen_capture

        try:
            params = self._verify_json_format_args(params)
        except ValueError as e:
            return f"ERROR: {e}"
        path = params['path']
        crop_region_str = params.get('crop_region')  # optional "x,y,w,h"

        # Check SCREEN_CAPTURE_ENABLED flag (Fix #1)
        if os.environ.get('SCREEN_CAPTURE_ENABLED', 'True').lower() not in ('true', '1', 'yes'):
            return 'ERROR: Screen capture is disabled by operator configuration.'

        temp_png: Path | None = None  # track temp file for cleanup
        crop_tmp: Path | None = None  # track cropped temp file for cleanup
        try:
            # Check for screen capture directives BEFORE _resolve_path() to avoid path validation errors
            if path == '__screen_capture' or path.startswith('__screen_capture:'):
                monitor_index = None
                if path.startswith('__screen_capture:'):
                    idx_str = path[len('__screen_capture:'):]
                    try:
                        monitor_index = int(idx_str)
                        if monitor_index < 0:
                            raise ValueError('Monitor index must be non-negative')
                    except ValueError:
                        return 'ERROR: Invalid screen capture format. Use __screen_capture or __screen_capture:N where N is a non-negative integer.'

                try:
                    png_bytes = screen_capture.capture_screen(monitor_index=monitor_index)
                except ImportError as e:
                    return f"ERROR: {str(e)}"
                except ValueError as e:
                    return f"ERROR: {str(e)}"
                except Exception as e:
                    msg = str(e)
                    logger.exception('Screen capture failed for __screen_capture directive')
                    if 'display' in msg.lower():
                        return 'ERROR: Screen capture requires a graphical display. No display server detected.'
                    return f"ERROR: Screen capture failed: {msg}"

                # Save to temp file, then fall through to normal image handling (including captions)
                tmp_fd, tmp_png_path = tempfile.mkstemp(suffix='.png', prefix='capture_view_')
                os.close(tmp_fd)
                with open(tmp_png_path, 'wb') as f:
                    f.write(png_bytes)
                temp_png = Path(tmp_png_path)
                logger.info('Screen capture completed via __screen_capture directive' +
                            (f":{monitor_index}" if monitor_index is not None else ''))
                # Fall through with the temp file path so normal image processing applies

            elif path.startswith('__window_capture:'):
                pid_str = path[len('__window_capture:'):]
                try:
                    pid = int(pid_str)
                    if pid <= 0:
                        raise ValueError('PID must be positive')
                except ValueError:
                    return 'ERROR: Invalid window capture format. Use __window_capture:PID where PID is a positive integer.'

                try:
                    png_bytes = screen_capture.capture_window_by_pid(pid)
                except ImportError as e:
                    return f"ERROR: {str(e)}"
                except ValueError as e:
                    msg = str(e)
                    if 'No visible window found' in msg or 'No window found' in msg:
                        return f"ERROR: {msg}. The process may not have a UI or may be hidden."
                    return f"ERROR: {msg}"
                except RuntimeError as e:
                    msg = str(e)
                    if 'display' in msg.lower():
                        return 'ERROR: Screen capture requires a graphical display. No display server detected.'
                    return f"ERROR: {msg}"
                except Exception as e:
                    logger.exception(f"Window capture failed for PID {pid}")
                    return f"ERROR: Window capture for PID {pid} failed: {e}"

                # Save to temp file, then fall through to normal image handling (including captions)
                tmp_fd, tmp_png_path = tempfile.mkstemp(suffix='.png', prefix='capture_view_')
                os.close(tmp_fd)
                with open(tmp_png_path, 'wb') as f:
                    f.write(png_bytes)
                temp_png = Path(tmp_png_path)
                logger.info('Window capture completed via __window_capture:%d directive', pid)
                # Fall through with the temp file path so normal image processing applies

            elif is_http_url(path):
                # HTTP(S) image URL: download to a TEMPDIR file and fall through so the
                # existing pipeline treats it EXACTLY like a screen capture (skips
                # _resolve_path, gets dimensions, applies any crop_region, and the single
                # save_image_to_media call below persists it to the media folder ONCE).
                # Do NOT call save_image_to_media here — that would double-encode.
                try:
                    response = requests.get(
                        path,
                        headers=_HTTP_FETCH_HEADERS,
                        timeout=_HTTP_FETCH_TIMEOUT,
                    )
                    response.raise_for_status()

                    # Pre-download size guard: reject over-cap payloads via Content-Length
                    # BEFORE reading the body (cheap; avoids pulling a huge file down).
                    content_length = response.headers.get('Content-Length')
                    if content_length is not None:
                        try:
                            declared = int(content_length)
                        except (TypeError, ValueError):
                            declared = None
                        if declared is not None and declared > MAX_DATA_URL_SIZE:
                            response.close()
                            return (f"ERROR: Image too large to download ({declared / (1024 * 1024):.1f} MB "
                                    f"> {MAX_DATA_URL_SIZE // (1024 * 1024)} MB cap): {path}")

                    image_bytes = response.content
                except requests.RequestException as e:
                    return f"ERROR: Failed to download image from {path}: {e}"

                # Post-download backstop: the Content-Length check above is a fast path only.
                # When the header is absent (or lies), an over-cap body would otherwise be
                # written to disk — reject it here on the actual byte count instead.
                if len(image_bytes) > MAX_DATA_URL_SIZE:
                    return (f"ERROR: Image too large to download ({len(image_bytes) / (1024*1024):.1f} MB "
                            f"> {MAX_DATA_URL_SIZE // (1024*1024)} MB cap): {path}")

                # Deliberate EARLY validation: open+load the bytes before writing any temp
                # file so a non-image body yields a clear "URL did not return a valid
                # viewable image" error up front, rather than failing deeper in the pipeline.
                # save_image_to_media validates again later; this is intentional, not redundant.
                try:
                    _pil_img = Image.open(io.BytesIO(image_bytes))
                    _pil_img.load()
                except Exception:
                    return f"ERROR: URL did not return a valid viewable image ({path})."

                tmp_fd, tmp_png_path = tempfile.mkstemp(suffix='.png', prefix='url_view_')
                os.close(tmp_fd)
                with open(tmp_png_path, 'wb') as f:
                    f.write(image_bytes)
                temp_png = Path(tmp_png_path)
                logger.info('Image downloaded from URL via view_image: %s', path)
                # Fall through with the temp file path so normal image processing applies

            try:
                resolved = self._resolve_path(path) if not temp_png else None
            except ValueError as e:
                return f"ERROR: {str(e)}"

            if temp_png:
                # Captured image — use the temp file directly
                resolved = temp_png
            elif not resolved.exists():
                return f"ERROR: Image not found: {path}"

            # Validate it's actually an image file (skip for captured PNGs)
            if not temp_png and resolved.suffix.lower() not in ViewImage.IMAGE_EXTENSIONS:
                return f"ERROR: '{path}' is not a recognized image file (supported: {', '.join(e.lstrip('.').upper() for e in sorted(ViewImage.IMAGE_EXTENSIONS))})"

            # SVG files need conversion to PNG (PIL/Pillow can't read SVG natively)
            if resolved.suffix.lower() == '.svg':
                temp_png = self._convert_svg_to_png(resolved)

            # Determine the source path for image processing (temp_png takes priority)
            source_path = str(temp_png) if temp_png else str(resolved)

            # Open the image ONCE: get dimensions AND perform the crop in the same context.
            orig_width, orig_height = None, None
            crop_x = crop_y = crop_w = crop_h = None  # parsed values for caption reuse
            try:
                from PIL import Image as _PILImage
                with _PILImage.open(source_path) as img:
                    orig_width, orig_height = img.size

                    # Apply crop_region if provided (must happen BEFORE any resizing)
                    if crop_region_str:
                        try:
                            parts = [p.strip() for p in crop_region_str.split(',')]
                            if len(parts) != 4:
                                return f"ERROR: Invalid crop_region '{crop_region_str}'. Expected format: 'x,y,w,h' (4 comma-separated integers)."
                            x, y, w, h = (int(p) for p in parts)
                        except ValueError:
                            return f"ERROR: Invalid crop_region '{crop_region_str}'. All values must be integers. Example: '100,200,500,300'"

                        # Validate against actual image dimensions (always available here)
                        if x < 0 or y < 0:
                            return f"ERROR: crop_region coordinates must be non-negative. Got x={x}, y={y}."
                        if w <= 0 or h <= 0:
                            return f"ERROR: crop_region width and height must be positive. Got w={w}, h={h}."
                        if x + w > orig_width:
                            return f"ERROR: crop_region out of bounds. Region (x={x}, y={y}, w={w}, h={h}) extends beyond image width {orig_width}. Right edge would be at x={x + w}."
                        if y + h > orig_height:
                            return f"ERROR: crop_region out of bounds. Region (x={x}, y={y}, w={w}, h={h}) extends beyond image height {orig_height}. Bottom edge would be at y={y + h}."

                        # Perform the crop and save to a temp file
                        cropped = img.crop((x, y, x + w, y + h))
                        tmp_fd, crop_tmp_str = tempfile.mkstemp(suffix='.png', prefix='crop_view_')
                        os.close(tmp_fd)
                        cropped.save(crop_tmp_str, format='PNG')
                        crop_tmp = Path(crop_tmp_str)
                        source_path = str(crop_tmp)
                        crop_x, crop_y, crop_w, crop_h = x, y, w, h

            except Exception as e:
                # If we can't open the image for dimensions, that's non-fatal (caption will omit size).
                # But if crop_region was requested and we failed, it IS fatal.
                if crop_region_str:
                    return f"ERROR: Failed to process image for cropping '{crop_region_str}': {e}. Ensure the image is valid."
                # Otherwise continue without dimensions

            # Save image to media dir (path-based) with base64 fallback
            caption_parts = [f"Viewing image: {path}"]
            if orig_width is not None and orig_height is not None:
                caption_parts.append(f"({orig_width}x{orig_height})")
            if crop_x is not None:
                caption_parts.append(f"[cropped region x={crop_x},y={crop_y},w={crop_w},h={crop_h}]")
            caption = ' '.join(caption_parts)

            # Only TRANSIENT inserts (screen/window capture, SVG->PNG conversion, or a
            # crop) have no stable on-disk file to reuse — they MUST be saved so the agent
            # can re-view them later. When neither temp_png nor crop_tmp is set we are
            # viewing an existing plain image file directly, so reusing its path avoids
            # writing a redundant duplicate copy (save_image_to_media always mints a new
            # filename and never reuses an existing one).
            needs_save = bool(temp_png) or bool(crop_tmp)

            if not needs_save:
                # Existing on-disk file: reuse the already-resolved absolute path as the
                # media path. Normalize to forward slashes to match save_image_to_media's
                # return format so downstream consumers see a consistent path shape.
                media_path = str(resolved).replace('\\', '/')
                # Reuse-don't-duplicate: a source that already lives under the media root is
                # never copied again (re-saving would mint a duplicate filename of a file that
                # is already there). This plain branch already reuses in place for every plain
                # file; derived artifacts (capture/URL, SVG->PNG, crop) are NEW files and are
                # saved on the path below, so they are deliberately NOT caught here.
                suffix = (' (existing file, no copy saved; already in media store)'
                          if is_under_media_root(resolved) else ' (existing file, no copy saved)')
                return [
                    # Leave the image item UNCAPTIONED so the return-path guard
                    # (_has_uncaptioned_images) triggers a genuine vision/LLM caption via
                    # caption_images(). The separate text item carries the descriptive line
                    # for text-only agents; it does NOT count as an image caption, so it
                    # cannot suppress real captioning. (Reverts 5089a51's pre-filled caption.)
                    ContentItem(image=media_path),
                    ContentItem(text=f"{caption}{suffix}")
                ]

            try:
                media_path = save_image_to_media(
                    image_source=source_path,
                    max_short_side=IMAGE_MAX_SHORT_SIDE,
                )
                return [
                    # Leave the image item UNCAPTIONED so the return-path guard
                    # (_has_uncaptioned_images) triggers a genuine vision/LLM caption via
                    # caption_images(). The separate text item carries the descriptive line
                    # for text-only agents; it does NOT count as an image caption, so it
                    # cannot suppress real captioning. (Reverts 5089a51's pre-filled caption.)
                    ContentItem(image=media_path),
                    ContentItem(text=f"{caption} Saved to: {media_path}")
                ]
            except MediaStorageError as e:
                # Fallback to base64 if media storage fails (disk full, permissions, etc.)
                logger.warning(f"Media storage failed for view_image, falling back to base64: {e}")
                try:
                    base64_data_url = encode_image_as_base64(source_path, max_short_side_length=IMAGE_MAX_SHORT_SIDE)
                except Exception as enc_err:
                    # Fall back to file:// URL if encoding also fails
                    logger.warning(f"Failed to encode image as base64 '{source_path}': {enc_err}. Using file:// URL.")
                    fallback_path = crop_tmp if crop_tmp else (temp_png if temp_png else resolved)
                    base64_data_url = str(fallback_path.as_uri())

                return [
                    # Leave uncaptioned so the return path generates a real vision/LLM
                    # caption (same rationale as the media-path branch above).
                    ContentItem(image=base64_data_url),
                    ContentItem(text=f"{caption} Media storage failed; served inline (base64). Source: {source_path}")
                ]
        except (ValueError, TypeError) as e:
            # SVG parse errors from cairosvg come through as ValueError/TypeError
            return f"ERROR: SVG parse error in '{path}': {e}"
        except Exception as e:
            logger.exception(f"Unexpected error viewing image '{path}'")
            return f"ERROR: Error viewing image: {str(e)}"
        finally:
            # Clean up the temp PNG file after serving (best-effort). Only delete files
            # under the system tempdir so a persistent media file is never unlinked.
            if temp_png and os.path.exists(temp_png) and _is_temp_file(temp_png):
                try:
                    os.remove(temp_png)
                except OSError:
                    pass  # non-critical cleanup failure
            # Clean up the cropped temp file (same tempdir-only guard).
            if crop_tmp and os.path.exists(crop_tmp) and _is_temp_file(crop_tmp):
                try:
                    os.remove(crop_tmp)
                except OSError:
                    pass  # non-critical cleanup failure


@register_tool('view_media', allow_overwrite=True)
class ViewMedia(BaseTool, PathResolutionMixin):
    """View an image, audio, or video file with optional crop / slice / extract.

    Adds audio + video on top of ``view_image`` (whose image plumbing is reused
    verbatim, not forked):
      * image: ``crop_region`` (delegates to ``view_image``).
      * audio/video: ``time_range`` ("start,end" seconds) -> ffmpeg ``-c copy`` slice.
      * video: ``frame_at`` (seconds) -> extract one frame as a PNG image.
      * video: ``audio_track`` -> extract the audio track as a 16 kHz mono WAV.

    Returns a ``list[ContentItem]`` (same contract as ``view_image``): one media
    item (image/audio/video), left UNCAPTIONED so the return-path guard can fire a
    genuine caption, plus a descriptive text item. ffmpeg is required only for the
    slice / extract operations; a plain view works without it.
    """

    # Single source of truth for view_media extension -> modality dispatch. The
    # image set is taken directly from ViewImage.IMAGE_EXTENSIONS so image
    # recognition never drifts from the shared image pipeline.
    _MODALITY_EXTS = {
        'image': ViewImage.IMAGE_EXTENSIONS,
        'audio': {'.wav', '.mp3', '.flac', '.ogg', '.m4a', '.opus', '.aac'},
        'video': {'.mp4', '.mkv', '.mov', '.webm', '.avi', '.m4v'},
    }

    _SUPPORTED_MEDIA_HELP = (
        'Supported media types: ' + ', '.join(sorted(ext.lstrip('.').upper() for exts in _MODALITY_EXTS.values() for ext in exts))
    )

    name = 'view_media'
    description = TOOL_METADATA['view_media']['description']
    parameters = tool_params(
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['view_media']['parameters']['path']
            },
            'crop_region': {
                'type': 'string',
                'description': TOOL_METADATA['view_media']['parameters']['crop_region']
            },
            'time_range': {
                'type': 'string',
                'description': TOOL_METADATA['view_media']['parameters']['time_range']
            },
            'frame_at': {
                'type': 'number',
                'description': TOOL_METADATA['view_media']['parameters']['frame_at']
            },
            'audio_track': {
                'type': 'boolean',
                'description': TOOL_METADATA['view_media']['parameters']['audio_track']
            },
        },
        required=['path'],
    )

    def __init__(self, cfg: Optional[dict] = None, **kwargs: Any) -> None:
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')

    # ------------------------------------------------------------------ #
    #  Small helpers                                                      #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _media_ext(path: str) -> str:
        """Extension (lower-case, leading dot) used for dispatch — works for both
        local paths and http(s) URLs (query/fragment stripped via urlsplit)."""
        if is_http_url(path):
            return Path(urlsplit(path).path).suffix.lower()
        return Path(path).suffix.lower()

    @classmethod
    def _modality_for_ext(cls, ext: str) -> Optional[str]:
        for modality, exts in cls._MODALITY_EXTS.items():
            if ext in exts:
                return modality
        return None

    @staticmethod
    def _parse_time_range(time_range_str: str) -> tuple:
        """Parse "start,end" seconds into (start, end). Raises ValueError with a
        clear message on bad input. Enforces 0 <= start < end (clamp past EOF is
        left to ffmpeg, so an over-long ``end`` is allowed)."""
        parts = [p.strip() for p in time_range_str.split(',')]
        if len(parts) != 2:
            raise ValueError(f"Invalid time_range '{time_range_str}'. Expected 'start,end' in seconds (two numbers).")
        try:
            start = float(parts[0])
            end = float(parts[1])
        except ValueError:
            raise ValueError(f"Invalid time_range '{time_range_str}'. Both values must be numbers (seconds).")
        if start < 0 or end <= start:
            raise ValueError(f"Invalid time_range '{time_range_str}'. Need 0 <= start < end; got start={start}, end={end}.")
        return start, end

    @staticmethod
    def _run_ffmpeg(ffmpeg_bin: str, args: list, log_path: str) -> int:
        """Run an ffmpeg command, capturing all output to ``log_path`` (a temp
        FILE, never a pipe — so a huge stderr cannot deadlock or flood the result).
        Returns the exit code. ``args`` is an argv list; never ``shell=True``."""
        with open(log_path, 'wb') as logf:
            proc = subprocess.run(args, stdout=logf, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, check=False)
        return proc.returncode

    @staticmethod
    def _tail(path: str, max_lines: int = 15) -> str:
        """Return the last ``max_lines`` lines of a log file, for ERROR tails."""
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                lines = f.read().splitlines()
            return ' | '.join(lines[-max_lines:])
        except OSError:
            return '<no ffmpeg log>'

    @classmethod
    def _save_artifact(cls, source_path: str, modality: str, ext: str) -> str:
        """Persist a derived ffmpeg artifact into the media store (a NEW file, so
        it is always saved — unlike a plain-viewed source). On storage failure fall
        back to an inline base64 / data-URI value."""
        ext_no_dot = ext.lstrip('.')
        try:
            if modality == 'image':
                return save_image_to_media(image_source=str(source_path), max_short_side=IMAGE_MAX_SHORT_SIDE)
            return save_media_to_media(source=str(source_path), media_type=modality, ext=ext_no_dot)
        except MediaStorageError as e:
            logger.warning('view_media: media storage failed (%s); falling back to inline base64: %s', modality, e)
            return cls._encode_inline(source_path, modality, ext_no_dot)

    @classmethod
    def _encode_inline(cls, source_path: str, modality: str, ext: str) -> str:
        """Base64 fallback when media storage fails (disk full, permissions, ...),
        mirroring view_image's fallback. Last resort is a file:// URL."""
        try:
            if modality == 'image':
                return encode_image_as_base64(str(source_path), max_short_side_length=IMAGE_MAX_SHORT_SIDE)
            if modality == 'video':
                return encode_video_as_base64(str(source_path))
            # encode_audio_as_base64 returns PURE base64; wrap so the ContentItem
            # value matches the data-URI shape used for the other modalities.
            return f'data:audio/{ext};base64,{encode_audio_as_base64(str(source_path))}'
        except Exception as enc_err:
            logger.warning('view_media: inline encode failed (%s); using file:// URL: %s', modality, enc_err)
            return str(Path(source_path).as_uri())

    # ------------------------------------------------------------------ #
    #  Best-effort ffprobe metadata (BUG_0283)                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _format_duration(seconds: object, force_hours: bool = False) -> str:
        """Render a duration (seconds, as ffprobe reports it) as ``MM:SS``, or
        ``HH:MM:SS`` when it spans at least an hour or ``force_hours`` is set.
        Videos always carry the hour field (``00:01:23``); audio shows minutes
        until it exceeds one hour. Returns ``''`` for missing/unparseable input."""
        if seconds is None:
            return ''
        try:
            total = int(round(float(seconds)))
        except (TypeError, ValueError):
            return ''
        if total < 0:
            return ''
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        if h or force_hours:
            return f'{h:02d}:{m:02d}:{s:02d}'
        return f'{m:02d}:{s:02d}'

    @staticmethod
    def _parse_frame_rate(value: object) -> str:
        """Parse an ffprobe ``avg_frame_rate`` fraction (e.g. ``'30/1'``,
        ``'30000/1001'``) into a short fps string (``'30'`` / ``'29.97'``).
        Returns ``''`` for unknown (``'0/0'``) or malformed values."""
        if not isinstance(value, str) or '/' not in value:
            return ''
        try:
            num, den = (float(x) for x in value.split('/', 1))
            fps = num / den
        except (TypeError, ValueError, ZeroDivisionError):
            return ''
        if fps <= 0:
            return ''
        rounded = round(fps)
        if abs(fps - rounded) < 1e-6:
            return str(rounded)
        return f'{fps:.2f}'

    def _probe_media_metadata(self, input_path: str, modality: str) -> str:
        """Best-effort ffprobe summary appended to a view_media caption.

        Returns a short parenthesised string such as ``(1920x1080, 30fps,
        00:01:23, h264)`` for video or ``(44.1kHz, stereo, 03:45, flac)`` for
        audio, or ``''`` when ffprobe is unavailable, the probe fails, or no
        useful field is found. Best-effort by contract: it never raises and a
        plain view still works with no ffmpeg installed. Probe failures (non-zero
        exit / exception) are logged at WARNING with a [MEDIA_PROBE] tag; the
        ffprobe-not-on-PATH case stays silent (documented no-ffmpeg contract)."""
        ffprobe_bin = shutil.which('ffprobe')
        if not ffprobe_bin:
            return ''  # documented contract: plain view works without ffmpeg
        try:
            proc = subprocess.run(
                [ffprobe_bin, '-v', 'error',
                 '-show_entries', 'format=duration:stream=width,height,avg_frame_rate,'
                                  'sample_rate,channels,codec_name',
                 '-of', 'json', str(input_path)],
                capture_output=True, text=True, timeout=5,
                stdin=subprocess.DEVNULL, check=False,
            )
            if proc.returncode != 0:
                logger.warning('[MEDIA_PROBE] ffprobe failed (rc=%d) for %s: %s', proc.returncode, input_path, proc.stderr.strip()[:200])
                return ''
            data = json.loads(proc.stdout)
            fmt = data.get('format') or {}
            streams = data.get('streams') or []
            parts = []

            if modality == 'video':
                # A video file may also carry an audio stream; pick the one with dims.
                stream = next((s for s in streams if s.get('width') and s.get('height')), {})
                width, height = stream.get('width'), stream.get('height')
                if width and height:
                    parts.append(f'{width}x{height}')
                fps = self._parse_frame_rate(stream.get('avg_frame_rate'))
                if fps:
                    parts.append(f'{fps}fps')
                duration = self._format_duration(fmt.get('duration'), force_hours=True)
                if duration:
                    parts.append(duration)
                if stream.get('codec_name'):
                    parts.append(stream['codec_name'])
            elif modality == 'audio':
                stream = next((s for s in streams if s.get('sample_rate')), {})
                sample_rate = stream.get('sample_rate')
                if sample_rate is not None:
                    try:
                        parts.append(f'{float(sample_rate) / 1000:g}kHz')
                    except (TypeError, ValueError):
                        pass
                channels = stream.get('channels')
                if channels is not None:
                    try:
                        n = int(channels)
                        parts.append({1: 'mono', 2: 'stereo'}.get(n, f'{n}ch'))
                    except (TypeError, ValueError):
                        pass
                duration = self._format_duration(fmt.get('duration'))
                if duration:
                    parts.append(duration)
                if stream.get('codec_name'):
                    parts.append(stream['codec_name'])

            return '(' + ', '.join(parts) + ')' if parts else ''
        except Exception as e:
            logger.warning('[MEDIA_PROBE] ffprobe probe failed for %s: %s', input_path, e)
            return ''

    # ------------------------------------------------------------------ #
    #  Main call()                                                        #
    # ------------------------------------------------------------------ #

    def call(self, params: str, **kwargs):
        from agent_cascade.llm.schema import ContentItem

        try:
            params = self._verify_json_format_args(params)
        except ValueError as e:
            return f"ERROR: {e}"

        path = params['path']
        crop_region_str = params.get('crop_region')
        time_range_str = params.get('time_range')
        frame_at = params.get('frame_at')  # None or number (0.0 is a valid frame)
        audio_track = bool(params.get('audio_track'))
        extract_requested = (frame_at is not None) or audio_track
        slice_requested = time_range_str is not None

        # One operation per call: a slice and an extract are mutually exclusive.
        if frame_at is not None and audio_track:
            return 'ERROR: frame_at and audio_track are mutually exclusive; request one extract per call.'
        if slice_requested and extract_requested:
            return ('ERROR: time_range cannot be combined with frame_at/audio_track; request either a slice '
                    'or a single extract (frame_at/audio_track), not both.')

        # Image targets (capture directive / image URL / image file) reuse view_image
        # verbatim. The audio/video operations never apply to images.
        is_capture = path == '__screen_capture' or path.startswith('__screen_capture:') or path.startswith('__window_capture:')
        ext = self._media_ext(path)
        modality = self._modality_for_ext(ext)

        if is_capture or modality == 'image':
            if slice_requested or extract_requested:
                return 'ERROR: time_range/frame_at/audio_track are not applicable to images (use crop_region for a crop).'
            return self._delegate_image(path, crop_region_str)

        # Non-image target: crop is meaningless, and the extension must resolve.
        if crop_region_str:
            return 'ERROR: crop_region applies only to images; for audio/video use time_range to trim.'
        if modality is None:
            return f"ERROR: Unsupported media type for '{path}' (unknown extension '{ext or '<none>'}'). {self._SUPPORTED_MEDIA_HELP}"

        # frame_at / audio_track are video-only operations.
        if modality == 'audio' and extract_requested:
            return 'ERROR: frame_at/audio_track are video-only; audio files support plain view and time_range only.'

        # Validate requested operations up front so a bad time_range/frame_at never
        # reaches ffmpeg.
        if slice_requested:
            try:
                start, end = self._parse_time_range(time_range_str)
            except ValueError as e:
                return f'ERROR: {e}'
            duration = end - start
        if frame_at is not None and frame_at < 0:
            return f'ERROR: frame_at must be non-negative seconds; got {frame_at}.'

        temp_paths: list[Path] = []  # transient ffmpeg/log files, cleaned in finally

        # Resolve the working input: a media URL is downloaded and persisted to the
        # media store (it is transient, so it must be saved); a local path is resolved
        # for in-place plain view / ffmpeg input.
        try:
            if is_http_url(path):
                try:
                    response = requests.get(path, headers=_HTTP_FETCH_HEADERS, timeout=_HTTP_FETCH_TIMEOUT)
                    response.raise_for_status()
                except requests.RequestException as e:
                    return f"ERROR: Failed to download media from {path}: {e}"
                if len(response.content) > MAX_DATA_URL_SIZE:
                    return (f"ERROR: Media too large to download ({len(response.content) / (1024 * 1024):.1f} MB "
                            f"> {MAX_DATA_URL_SIZE // (1024 * 1024)} MB cap): {path}")
                try:
                    input_path = save_media_to_media(source=response.content, media_type=modality, ext=ext.lstrip('.'))
                except MediaStorageError as e:
                    return f"ERROR: Failed to persist downloaded {modality} from {path}: {e}"
            else:
                resolved = self._resolve_path(path)
                if not resolved.exists():
                    return f"ERROR: {modality.capitalize()} file not found: {path}"
                input_path = str(resolved)
        except ValueError as e:
            return f"ERROR: {str(e)}"

        try:
            # --- plain view: reuse the source path (reuse-don't-duplicate) ---
            if not slice_requested and not extract_requested:
                media_path = input_path.replace('\\', '/')
                suffix = (' (existing file, no copy saved; already in media store)'
                          if is_under_media_root(input_path) else ' (existing file, no copy saved)')
                caption = f"Viewing {modality}: {path}"
                meta = self._probe_media_metadata(input_path, modality)
                if meta:
                    caption += f" {meta}"
                item = ContentItem(audio=media_path) if modality == 'audio' else ContentItem(video=media_path)
                return [item, ContentItem(text=f"{caption}{suffix}")]

            # --- ffmpeg required for every derived operation ---
            ffmpeg_bin = shutil.which('ffmpeg')
            if not ffmpeg_bin:
                return ('ERROR: ffmpeg is required for time_range/frame_at/audio_track but was not found on PATH.')

            # --- slice: ffmpeg -c copy, output keeps the input container/codec ---
            if slice_requested:
                out = self._mktemp_ext(ext, temp_paths, 'view_media_slice_')
                log = self._make_log(temp_paths)
                rc = self._run_ffmpeg(ffmpeg_bin, [ffmpeg_bin, '-y', '-ss', str(start), '-i', str(input_path),
                                                    '-t', str(duration), '-c', 'copy', str(out)], str(log))
                if rc != 0:
                    return f'ERROR: ffmpeg slice failed (exit {rc}) for {path} [{start}-{end}s]: {self._tail(str(log))}'
                if not out.exists() or out.stat().st_size == 0:
                    return f'ERROR: ffmpeg produced an empty slice for {path} [{start}-{end}s]: {self._tail(str(log))}'
                media_path = self._save_artifact(str(out), modality, ext)
                caption = f"Viewing {modality} slice: {path} [{start:g}-{end:g}s]"
                meta = self._probe_media_metadata(str(out), modality)
                if meta:
                    caption += f" {meta}"
                item = ContentItem(audio=media_path) if modality == 'audio' else ContentItem(video=media_path)
                return [item, ContentItem(text=f"{caption} Saved to: {media_path}")]

            # --- video-only extracts ---
            if frame_at is not None:
                out = self._mktemp_ext('.png', temp_paths, 'view_media_frame_')
                log = self._make_log(temp_paths)
                rc = self._run_ffmpeg(ffmpeg_bin, [ffmpeg_bin, '-y', '-ss', str(frame_at), '-i', str(input_path),
                                                    '-frames:v', '1', '-f', 'image2', str(out)], str(log))
                if rc != 0:
                    return f'ERROR: ffmpeg frame extract failed (exit {rc}) at {frame_at}s for {path}: {self._tail(str(log))}'
                if not out.exists() or out.stat().st_size == 0:
                    return f'ERROR: ffmpeg produced an empty frame at {frame_at}s for {path}: {self._tail(str(log))}'
                media_path = self._save_artifact(str(out), 'image', '.png')
                caption = f"Viewing video frame at {frame_at:g}s: {path}"
                # Probe the source video (not the PNG) for resolution/fps context.
                meta = self._probe_media_metadata(input_path, modality)
                if meta:
                    caption += f" {meta}"
                return [ContentItem(image=media_path), ContentItem(text=f"{caption} Saved to: {media_path}")]

            if audio_track:
                out = self._mktemp_ext('.wav', temp_paths, 'view_media_track_')
                log = self._make_log(temp_paths)
                rc = self._run_ffmpeg(ffmpeg_bin, [ffmpeg_bin, '-y', '-i', str(input_path), '-vn',
                                                    '-acodec', 'pcm_s16le', '-ar', '16000', '-ac', '1', str(out)], str(log))
                if rc != 0:
                    return f'ERROR: ffmpeg audio-track extract failed (exit {rc}) for {path}: {self._tail(str(log))}'
                if not out.exists() or out.stat().st_size == 0:
                    return f'ERROR: ffmpeg produced an empty audio track for {path}: {self._tail(str(log))}'
                media_path = self._save_artifact(str(out), 'audio', '.wav')
                caption = f"Viewing video audio track: {path}"
                meta = self._probe_media_metadata(str(out), 'audio')
                if meta:
                    caption += f" {meta}"
                return [ContentItem(audio=media_path), ContentItem(text=f"{caption} Saved to: {media_path}")]

        except (ValueError, TypeError) as e:
            return f"ERROR: view_media failed for '{path}': {e}"
        except Exception as e:
            logger.exception(f"Unexpected error viewing media '{path}'")
            return f"ERROR: Error viewing media: {str(e)}"
        finally:
            # Best-effort cleanup of transient ffmpeg outputs / logs. Only delete
            # files under the system tempdir so a persisted media file is never unlinked.
            for p in temp_paths:
                try:
                    if p.exists() and _is_temp_file(p):
                        os.remove(p)
                except OSError:
                    pass  # non-critical cleanup failure

    # ------------------------------------------------------------------ #
    #  Delegation / temp helpers                                        #
    # ------------------------------------------------------------------ #

    def _delegate_image(self, path: str, crop_region_str: Optional[str]):
        """Hand an image target (file / http image URL / capture directive) to
        ViewImage so the image plumbing (SVG->PNG, crop, capture, base64 fallback,
        reuse-don't-duplicate) is reused verbatim rather than forked."""
        payload = {'path': path}
        if crop_region_str:
            payload['crop_region'] = crop_region_str
        return ViewImage(agent_pool=self.agent_pool).call(json.dumps(payload))

    @staticmethod
    def _mktemp_ext(suffix: str, temp_paths: list, prefix: str) -> Path:
        """Create a closed temp file with the given suffix and track it."""
        fd, name = tempfile.mkstemp(suffix=suffix, prefix=prefix)
        os.close(fd)
        p = Path(name)
        temp_paths.append(p)
        return p

    @staticmethod
    def _make_log(temp_paths: list) -> Path:
        """Create a temp log file for ffmpeg output capture and track it."""
        fd, name = tempfile.mkstemp(suffix='.log', prefix='view_media_ffmpeg_')
        os.close(fd)
        p = Path(name)
        temp_paths.append(p)
        return p


@register_tool('write_file', allow_overwrite=True)
class WriteFile(BaseTool, PathResolutionMixin):
    """Writes content to a specified file in the local filesystem."""

    name = 'write_file'
    description = TOOL_METADATA['write_file']['description']
    parameters = tool_params(
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['write_file']['parameters']['path']
            },
            'content': {
                'type': 'string',
                'description': TOOL_METADATA['write_file']['parameters']['content']
            },
            'justification': {
                'type': 'string',
                'description': TOOL_METADATA['write_file']['parameters']['justification']
            }
        },
        required=['path', 'content'],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    def pre_validate_args(self, params):
        """Normalize sibling-tool payload aliases BEFORE schema validation.

        BUG_0077 (renamed-key variant): the model's habit is to send the payload under a
        sibling tool's key (edit_file's 'new_content', or 'text'/'replacement'/'body').
        write_file declares no additionalProperties:false, so that key would be silently
        dropped and the call would fail on a missing 'content'. Coerce only when 'content'
        is absent/empty and EXACTLY one *string* alias is present and non-empty, then log
        the notice. Runs before validation so the dispatch gate validates the same shape
        call() sees. Content is passed through untouched (the base class does not sanitize
        per-value text, so no override of _verify_json_format_args is needed).
        """
        if isinstance(params, str):
            try:
                parsed = json_loads(params)
            except Exception:
                parsed = None
        else:
            parsed = params
        if isinstance(parsed, dict) and not parsed.get('content'):
            _ALIASES = ('new_content', 'text', 'replacement', 'body')
            # Only coerce string payloads: a non-string under an alias is a genuine type error,
            # not a misnamed text payload — leave it to the schema so the error stays clean.
            present = [a for a in _ALIASES if isinstance(parsed.get(a), str) and parsed[a]]
            if len(present) == 1:
                alias = present[0]
                parsed = dict(parsed)
                parsed['content'] = parsed.pop(alias)
                logger.info("write_file: coerced alias %r -> 'content'", alias)
                return parsed  # pass the coerced dict straight through (no re-parse)
        return params

    def call(self, params: str, **kwargs) -> str:
        import re

        # --- Robust Fallback for Non-JSON Input ---
        # Handles the case where the model emits "path\n```code```" instead of JSON
        if isinstance(params, str) and not params.strip().startswith('{'):
            match = re.search(r'^(?:path:?\s*)?([^\n`]+)\s*?\n*?```[^\n]*\n(.*?)\n?```', params.strip(),
                              re.DOTALL | re.IGNORECASE)
            if match:
                path = match.group(1).strip()
                content = match.group(2)
                return self.agent_pool.operation_manager.write_file(
                    path=path,
                    content=content,
                    agent_name=self._get_agent_name(kwargs),
                    justification='',  # Non-JSON fallback: no justification available from LLM
                )

        # --- Standard JSON Path ---
        try:
            params_json = self.validate_args(params)
        except ValueError as e:
            return f"ERROR: {e}"
        path = params_json.get('path')
        content = params_json.get('content', '')
        justification = params_json.get('justification', '')
        dry_run = params_json.get('dry_run', False)

        # Content is written exactly as delivered (raw parsed value). A leading ``` fence
        # is legitimate content and must be preserved. The legacy "path\n```code```"
        # non-JSON case is handled by the fallback path above.
        agent_name = self._get_agent_name(kwargs)
        # BUG_0425: forward dry_run only when truthy so a default (dry_run=False) call is
        # byte-identical to pre-BUG_0425 (no dry_run kwarg); dry_run=True still forwards it.
        om_kwargs = {}
        if dry_run:
            om_kwargs['dry_run'] = True
        return self.agent_pool.operation_manager.write_file(
            path=path,
            content=content,
            agent_name=agent_name,
            justification=justification,
            **om_kwargs,
        )


@register_tool('edit_file', allow_overwrite=True)
class EditFile(BaseTool, PathResolutionMixin):
    """Replaces text within a file."""

    name = 'edit_file'
    description = TOOL_METADATA['edit_file']['description']
    parameters = tool_params(
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['edit_file']['parameters']['path']
            },
            'old_content': {
                'type': 'string',
                'description': TOOL_METADATA['edit_file']['parameters']['old_content']
            },
            'new_content': {
                'type': 'string',
                'description': TOOL_METADATA['edit_file']['parameters']['new_content']
            },
            'match_mode': {
                'type': 'string',
                'enum': ['exact', 'heuristic', 'heuristic_agnostic', 'delete_and_insert'],
                'default': 'exact',
                'description': TOOL_METADATA['edit_file']['parameters']['match_mode']
            },
            'range': {
                'type': 'string',
                'description': TOOL_METADATA['edit_file']['parameters']['range']
            },
            'occurrence': {
                'type': 'integer',
                'minimum': -1,
                'description': TOOL_METADATA['edit_file']['parameters']['occurrence'],
                'oneOf': [{'const': -1}, {'type': 'integer', 'minimum': 1}]
            },
            'justification': {
                'type': 'string',
                'description': 'Why you need to edit this file'
            }
        },
        # path + new_content are always required. old_content is required for every mode
        # except delete_and_insert, which instead requires `range` (line-range surgery).
        # This allOf lets the schema own the conditional so the '' sentinel for old_content
        # in delete_and_insert mode is no longer needed.
        required=['path', 'new_content'],
        allOf=[
            {
                'if': {
                    'properties': {
                        'match_mode': {
                            'const': 'delete_and_insert'
                        }
                    },
                    'required': ['match_mode']
                },
                'then': {
                    'required': ['range']
                },
                'else': {
                    'required': ['old_content']
                }
            }
        ],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    def pre_validate_args(self, params):
        # Normalize legacy parameter names to current schema BEFORE validation so the
        # dispatch gate validates the same shape call() will see. Operates on a copy —
        # direct callers may pass their own dict and must never be mutated. Unparseable
        # input is returned unchanged so _verify_json_format_args reports a clean parse
        # error.
        if isinstance(params, str):
            try:
                p = json_loads(params)
            except (json.JSONDecodeError, ValueError, TypeError):
                return params
            if not isinstance(p, dict):
                return params
        else:
            p = params
        if not isinstance(p, dict):
            return params
        p = dict(p)
        if 'old_string' in p:
            if 'old_content' not in p:
                p['old_content'] = p['old_string']
            del p['old_string']
        if 'new_string' in p:
            if 'new_content' not in p:
                p['new_content'] = p['new_string']
            del p['new_string']
        return p

    def call(self, params: str, **kwargs) -> str:
        try:
            params_json = self.validate_args(params)
        except ValueError as e:
            return f"ERROR: {e}"
        path = params_json.get('path')
        old_content = params_json.get('old_content')
        new_content = params_json.get('new_content')
        match_mode = params_json.get('match_mode', 'exact')
        range_param = params_json.get('range')
        occurrence = params_json.get('occurrence')
        justification = params_json.get('justification', '')

        # new_content is used exactly as delivered (raw parsed value). A leading ``` fence
        # is legitimate content and must be preserved.
        if not path:
            return "ERROR: Missing 'path'."

        # Guard against tool-XML tag injection: a mangled payload that carries the tool's
        # own closing-tag / justification delimiters, or the ChatML/Hermes parameter-tag
        # family, would otherwise be written verbatim into the target file (silent corruption,
        # surfacing far from the cause). Reject it loudly instead. Legitimate code edits
        # rarely contain these exact fragments; their presence signals a leaked tag.
        # Opt-out: set allow_tool_xml_in_edits=true in pool_settings.json to bypass
        # this guard (e.g. when editing documentation that quotes tag text).
        _settings = getattr(self.agent_pool, 'settings', None) if self.agent_pool else None
        _skip_tag_guard = bool(getattr(_settings, 'allow_tool_xml_in_edits', False))
        if not _skip_tag_guard:
            _FORBIDDEN_FRAGMENTS = ('</new_content>', '</old_content>',
                                    '</new_string>', '</old_string>', '<justification>',
                                    '<parameter=', '</parameter=', '</parameter>',
                                    '</function>', '<function>')
            for _field_name, _val in (('old_content', old_content), ('new_content', new_content)):
                if isinstance(_val, str):
                    for _frag in _FORBIDDEN_FRAGMENTS:
                        if _frag in _val:
                            return (f"ERROR: {_field_name} contains the forbidden fragment "
                                    f"{_frag!r}, which looks like tool-XML markup that leaked into "
                                    f"the payload. The edit was NOT applied — re-issue it with clean content.")
        if match_mode == 'delete_and_insert':
            # An empty new_content is a legitimate delete-only call; jsonschema's
            # additionalProperties:false already rejects a replacement sent under a wrong
            # key ('content', 'text', 'replacement', 'new_text'), so no alias guard is needed.
            if new_content is None:
                new_content = ''
        else:
            if not old_content:
                return "ERROR: Missing 'old_content'. Please provide the exact text you want to replace."
            if new_content is None:
                # BUG_0110: a model-side ChatML/Hermes parameter tag (e.g. '</parameter=new_content>')
                # folded the intended new_content into another field, so the key never appears.
                # Make the error self-diagnosing (mirroring base.py's required-missing path):
                # echo the keys that WERE received and, if a tool-XML tag leaked into one of
                # them, name it — so the model re-issues instead of guessing at "param ordering".
                received = list(params_json.keys())
                leaked = next((frag for frag in _FORBIDDEN_FRAGMENTS
                               for val in params_json.values()
                               if isinstance(val, str) and frag in val), None)
                msg = (f"ERROR: Missing 'new_content' for match_mode='{match_mode}'. "
                       'Please provide the text you want to replace old_content with.'
                       f"  | received keys: {received}")
                if leaked:
                    msg += (f"  | A tool-XML parameter tag ({leaked!r}) appears to have leaked into "
                            'the payload — its text was absorbed by another field, so new_content '
                            'was never sent. Re-issue the call with clean, separate parameters.')
                return msg

        agent_name = self._get_agent_name(kwargs)
        dry_run = params_json.get('dry_run', False)
        # BUG_0425: forward dry_run only when truthy so a default (dry_run=False) call is
        # byte-identical to pre-BUG_0425 (no dry_run kwarg); dry_run=True still forwards it.
        om_kwargs = {}
        if dry_run:
            om_kwargs['dry_run'] = True
        return self.agent_pool.operation_manager.edit_file(
            path=path,
            agent_name=agent_name,
            old_content=old_content,
            new_content=new_content,
            match_mode=match_mode,
            range_param=range_param,
            occurrence=occurrence,
            justification=justification,
            **om_kwargs,
        )


@register_tool('list_dir', allow_overwrite=True)
class ListDir(BaseTool):
    """Lists the names of files and subdirectories directly within a specified directory path."""

    name = 'list_dir'
    description = TOOL_METADATA['list_dir']['description']
    parameters = tool_params(
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['path']
            },
            'recursive': {
                'type': 'boolean',
                'default': False,
                'description': TOOL_METADATA['list_dir']['parameters']['recursive']
            },
            'max_depth': {
                'type': 'integer',
                'default': -1,
                'minimum': -1,
                'description': TOOL_METADATA['list_dir']['parameters']['max_depth']
            },
            'include': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['include']
            },
            'exclude': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['exclude']
            },
            'sort_by': {
                'type': 'string',
                'enum': ['name', 'size', 'date', 'type'],
                'default': 'name',
                'description': TOOL_METADATA['list_dir']['parameters']['sort_by']
            },
            'show_summary': {
                'type': 'boolean',
                'default': False,
                'description': TOOL_METADATA['list_dir']['parameters']['show_summary']
            },
            'max_entries': {
                'type': 'integer',
                'default': 500,
                'minimum': 1,
                'maximum': MAX_LIST_DIR_ENTRIES,
                'description': TOOL_METADATA['list_dir']['parameters']['max_entries']
            },
            'min_size': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['min_size']
            },
            'max_size': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['max_size']
            },
            'modified_after': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['modified_after']
            },
            'modified_before': {
                'type': 'string',
                'description': TOOL_METADATA['list_dir']['parameters']['modified_before']
            },
            'files_only': {
                'type': 'boolean',
                'default': False,
                'description': TOOL_METADATA['list_dir']['parameters']['files_only']
            },
            'dirs_only': {
                'type': 'boolean',
                'default': False,
                'description': TOOL_METADATA['list_dir']['parameters']['dirs_only']
            },
            'skip_vcs': {
                'type': 'boolean',
                'default': True,
                'description': TOOL_METADATA['list_dir']['parameters']['skip_vcs']
            }
        },
        required=['path'],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')

    def call(self, params: str, **kwargs) -> str:
        try:
            params = self._verify_json_format_args(params)
        except (ValueError, jsonschema.ValidationError) as e:
            # BUG_0038: 'type' validators escape base.py's friendly conversion
            # (base.py:195 bare raise), so format the message here — never leak
            # the raw ValidationError dump ("Failed validating ... in schema").
            if isinstance(e, jsonschema.ValidationError):
                e = ValueError(f"invalid parameter(s) for tool '{self.name}': {e.message}")
            return f"ERROR: {e}"
        path = params.get('path', '.')
        recursive = params.get('recursive', False)
        max_depth = params.get('max_depth', -1)
        include = params.get('include')  # None if not provided
        exclude = params.get('exclude')  # None if not provided
        sort_by = params.get('sort_by', 'name')
        show_summary = params.get('show_summary', False)
        max_entries = params.get('max_entries', 500)
        min_size = params.get('min_size')
        max_size = params.get('max_size')
        modified_after = params.get('modified_after')
        modified_before = params.get('modified_before')
        files_only = bool(params.get('files_only', False))
        dirs_only = bool(params.get('dirs_only', False))
        skip_vcs = bool(params.get('skip_vcs', True))

        if files_only and dirs_only:
            return 'Error: files_only and dirs_only are mutually exclusive. Use only one.'

        # Get the truncation limit from agent/tool options
        char_limit = DEFAULT_LIST_DIR_CHAR_LIMIT
        if self.agent_pool:
            llm_cfg = getattr(self.agent_pool, 'llm_cfg', {})
            if isinstance(llm_cfg, dict):
                val = llm_cfg.get('list_dir_char_limit')
                if isinstance(val, (int, float, str)):
                    try:
                        char_limit = int(val)
                    except (ValueError, TypeError):
                        pass
        elif isinstance(self.cfg, dict):
            val = self.cfg.get('list_dir_char_limit')
            if isinstance(val, (int, float, str)):
                try:
                    char_limit = int(val)
                except (ValueError, TypeError):
                    pass

        agent_name = self._get_agent_name(kwargs)
        # BUG_0111: when the caller explicitly asks for an entry count, make that count the
        # authoritative limit and do NOT let the (undocumented) char budget silently cut below
        # it — pass char_limit=-1 so the entry cap governs. Default calls (no max_entries param)
        # keep the char-limit safety unchanged.
        if 'max_entries' in params:
            char_limit = -1
        return self.agent_pool.operation_manager.list_directory(
            path,
            recursive=recursive,
            max_depth=max_depth,
            include=include,
            exclude=exclude,
            sort_by=sort_by,
            show_summary=show_summary,
            max_entries=max_entries,
            char_limit=char_limit,
            agent_name=agent_name,
            min_size=min_size,
            max_size=max_size,
            modified_after=modified_after,
            modified_before=modified_before,
            files_only=files_only,
            dirs_only=dirs_only,
            skip_vcs=skip_vcs,
        )


@register_tool('grep', allow_overwrite=True)
class Grep(BaseTool):
    """Search for text patterns in files."""

    name = 'grep'
    description = TOOL_METADATA['grep']['description']
    parameters = tool_params(
        properties={
            'pattern': {
                'type': 'string',
                'description': TOOL_METADATA['grep']['parameters']['pattern']
            },
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['grep']['parameters']['path']
            },
            'include': {
                'type': 'string',
                'description': TOOL_METADATA['grep']['parameters']['include']
            },
            'exclude': {
                'type': 'string',
                'description': TOOL_METADATA['grep']['parameters']['exclude']
            },
            'ignore_vcs': {
                'type': 'boolean',
                'default': True,
                'description': TOOL_METADATA['grep']['parameters']['ignore_vcs']
            },
            'context': {
                'type': 'integer',
                'default': 0,
                'description': TOOL_METADATA['grep']['parameters']['context']
            },
            'smart_case': {
                'type': 'boolean',
                'default': True,
                'description': TOOL_METADATA['grep']['parameters']['smart_case']
            },
            'literal': {
                'type': 'boolean',
                'default': False,
                'description': TOOL_METADATA['grep']['parameters']['literal']
            },
            'count_only': {
                'type': 'boolean',
                'description': TOOL_METADATA['grep']['parameters']['count_only'],
                'default': False
            },
            'timeout': {
                'type':
                    'number',
                'description':
                    'Timeout in seconds for the grep operation (default: 5.0). Searches normally finish well under this; only raise it for very large codebases.',
                'default':
                    5.0
            }
        },
        required=['pattern'],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')

    def call(self, params: str, **kwargs) -> str:
        try:
            params = self._verify_json_format_args(params)
        except ValueError as e:
            return f"ERROR: {e}"
        pattern = params['pattern']
        path = params.get('path', '.')
        include = params.get('include')
        if include is None:
            include = '*'
        exclude = params.get('exclude')
        if exclude is None:
            exclude = ''
        # BUG_0056: comma-separated globs (e.g. "*.py,*.js") are supported —
        # split and applied per-pattern in operation_manager/grep.py.
        # FIX: Handle None/Null values properly for ignore_vcs
        # When JSON has "ignore_vcs": null, params.get('ignore_vcs', True) returns None (key exists)
        # We need to treat None as True (default behavior). Also handle string values.
        ignore_vcs = params.get('ignore_vcs')
        if ignore_vcs is None:
            ignore_vcs = True
        elif isinstance(ignore_vcs, str):
            ignore_vcs = ignore_vcs.lower() in ('true', '1', 'yes', 'on')
        else:
            ignore_vcs = bool(ignore_vcs)
        context = params.get('context', 0)
        smart_case = params.get('smart_case', True)
        # BUG_0190: count-only mode (per-file matching-line counts). None-safe like the
        # ignore_vcs coercion above — a JSON null must not crash the bool() coercion.
        count_only = params.get('count_only')
        if count_only is None:
            count_only = False
        elif isinstance(count_only, str):
            count_only = count_only.lower() in ('true', '1', 'yes', 'on')
        else:
            count_only = bool(count_only)
        literal = params.get('literal', False)
        # Default timeout comes from settings (DEFAULT_GREP_TIMEOUT); an explicit
        # caller value still overrides it.
        try:
            from agent_cascade.settings import DEFAULT_GREP_TIMEOUT as _default_grep_timeout
        except Exception:
            _default_grep_timeout = 5.0
        timeout = params.get('timeout', _default_grep_timeout)

        # Get the truncation limit from agent/tool options
        char_limit = 2000
        if hasattr(self, 'agent_pool') and self.agent_pool:
            llm_cfg = getattr(self.agent_pool, 'llm_cfg', {})
            char_limit = llm_cfg.get('grep_char_limit', char_limit)
        elif self.cfg.get('grep_char_limit'):
            char_limit = self.cfg.get('grep_char_limit')

        agent_name = self._get_agent_name(kwargs)
        spill_file_path = kwargs.get('spill_file_path')  # Pre-computed by orchestrator
        return self.agent_pool.operation_manager.grep(
            pattern,
            path,
            include,
            char_limit=int(char_limit),
            timeout=float(timeout),  # Pass the configurable timeout
            agent_name=agent_name,
            exclude=exclude,
            ignore_vcs=ignore_vcs,  # Already resolved to True/False, no need for bool()
            context=int(context),
            smart_case=bool(smart_case),
            literal=bool(literal),
            count_only=count_only,
            spill_file_path=spill_file_path)


def _looks_like_one_path(fragment: str) -> bool:
    """True when a comma-split fragment of a scalar ``path`` reads as a path or file name.

    Used only to recognise a caller that joined several paths into one string. A fragment
    qualifies when it carries a path separator (``a/b``, ``C:\\tmp\\a``) or ends in a short
    file extension (``a.md``).
    """
    if '\\' in fragment or '/' in fragment:
        return True
    stem, dot, ext = fragment.rpartition('.')
    if not dot or not stem or not 1 <= len(ext) <= 10:
        return False
    return all(ch.isalnum() or ch in '_-' for ch in ext)


def _comma_joined_path_parts(raw: str) -> Optional[list]:
    """Return the comma-split fragments when ``raw`` looks like SEVERAL paths in one string.

    ``None`` means "treat it as one literal path". The test is deliberately conservative so a
    legitimate comma inside a name still works: every fragment must be non-empty and look like a
    path/file name (see :func:`_looks_like_one_path`), e.g. ``a.md,b.md`` or
    ``C:\\w\\a.diff,C:\\w\\b.diff``. ``a,b.txt`` does not qualify (``a`` has neither a separator
    nor an extension), so a file named ``a,b.txt`` is untouched.
    """
    if ',' not in raw:
        return None
    parts = [p.strip() for p in raw.split(',')]
    if len(parts) < 2 or not all(parts):
        return None
    return parts if all(_looks_like_one_path(p) for p in parts) else None


@register_tool('delete_file', allow_overwrite=True)
class DeleteFile(BaseTool):
    """Delete a file or directory — auto-approved for agent-owned files, otherwise requires user approval. Creates a timestamped backup before deletion."""

    name = 'delete_file'
    description = TOOL_METADATA['delete_file']['description']

    parameters = tool_params(
        properties={
            'path': {**STRING_OR_STRING_ARRAY, 'description': TOOL_METADATA['delete_file']['parameters']['path']},
            'include': {
                'type': 'string',
                'description': TOOL_METADATA['delete_file']['parameters']['include']
            },
            'justification': {
                'type': 'string',
                'description': TOOL_METADATA['delete_file']['parameters']['justification']
            }
        },
        # 'path' (string or list) is required — enforced in call() so the error
        # message can name the missing input rather than failing schema validation.
        required=[],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    @staticmethod
    def _normalize_path(params):
        """Normalize the raw 'path' input BEFORE jsonschema validation.

        'path' accepts a single string OR a list of strings. A list is moved to
        the (hidden) 'paths' kwarg; non-string entries in a list are dropped so
        the strict oneOf schema (array of strings) validates cleanly. A scalar
        string that looks like several comma-joined paths is rejected (a string
        is one path). Returns (normalized_params, error_message); error_message
        is set for invalid input instead of surfacing a raw jsonschema
        ValidationError.
        """
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except (json.JSONDecodeError, ValueError):
                return params, None  # let _verify_json_format_args report the parse error
            if not isinstance(params, dict):
                return params, None
        raw = params.get('path')
        if raw is None:
            return params, None
        # BUG_0042: the LLM may send `path` as a JSON-array STRING ('["a","b"]')
        # instead of a real JSON array. Detect + parse it so the list->paths
        # normalization below fires. Conservative: only when the text looks like
        # a JSON array AND parses to a list of strings (a file literally named
        # '[weird]' parses to a non-list and is left untouched).
        if isinstance(raw, str):
            _s = raw.strip()
            if _s.startswith('[') and _s.endswith(']'):
                try:
                    _parsed = json.loads(_s)
                except (json.JSONDecodeError, ValueError):
                    _parsed = None
                if isinstance(_parsed, list) and all(isinstance(p, str) for p in _parsed):
                    raw = _parsed
        if isinstance(raw, list):
            valid = [p for p in raw if isinstance(p, str) and p.strip()]
            params = dict(params)
            params['paths'] = valid
            del params['path']
            return params, None
        if not isinstance(raw, str):
            return params, "ERROR: 'path' must be a string or a list of strings."
        # A scalar string is ONE path. Several paths joined by commas ("a.md,b.md") would
        # otherwise resolve as one literal name and silently delete nothing ("0 of 1
        # requested"), so reject it loudly and name the array form. Detection is conservative
        # (see _comma_joined_path_parts), and a genuine comma-in-name still has an escape
        # hatch: pass it as a one-element array, which is never re-split.
        parts = _comma_joined_path_parts(raw)
        if parts:
            return params, (
                f"ERROR: 'path' looks like {len(parts)} paths joined by commas, which is ONE "
                'path, so nothing was deleted. Pass a list instead: '
                "path=[\"a.md\", \"b.md\"]. If the comma is part of a single file name, pass "
                "it as a one-element list: path=[\"a,b.md\"].")
        return params, None

    def pre_validate_args(self, params):
        # BUG_0411: gate-only mirror of call()'s _normalize_path so the dispatch gate
        # validates the SAME shape call() sees — a list 'path' becomes the hidden
        # 'paths' kwarg, which is NOT a schema property and would otherwise trip the
        # strict oneOf. _normalize_path is the single source of truth (it returns a
        # (params, error) tuple and preserves the comma-joined-path rejection). call()
        # keeps its own call to capture the hidden 'paths' for the delete below.
        params, err = self._normalize_path(params)
        if err:
            raise ToolArgumentValidationError(
                err.removeprefix('ERROR: '),
                tool_name=self.name, reason='type_mismatch',
            )
        if isinstance(params, dict):
            params.pop('paths', None)
        return params

    def call(self, params: str, **kwargs) -> str:
        # Normalize input BEFORE schema validation (see _normalize_path). After
        # normalization 'path' is either absent (list input → hidden 'paths') or
        # a plain string, so the oneOf schema validates cleanly.
        params, err = self._normalize_path(params)
        if err:
            return err
        # 'paths' is a hidden internal arg injected by _normalize_path for list input;
        # it is not a schema property, so validate a copy without it, then reuse it below.
        hidden_paths = params.pop('paths', None) if isinstance(params, dict) else None
        try:
            params = self._verify_json_format_args(params)
        except (ValueError, jsonschema.ValidationError) as e:
            # BUG_0038: 'type' validators escape base.py's friendly conversion
            # (base.py:195 bare raise), so format the message here — never leak
            # the raw ValidationError dump ("Failed validating ... in schema").
            if isinstance(e, jsonschema.ValidationError):
                e = ValueError(f"invalid parameter(s) for tool '{self.name}': {e.message}")
            return f"ERROR: {e}"
        # After _normalize_path, 'path' is either absent (list input → hidden
        # 'paths') or a plain string. No 'required' in the schema on purpose:
        # list inputs legitimately omit it, so presence is checked here instead.
        raw = params.get('path')
        path = (raw or None) if isinstance(raw, str) else None
        paths = hidden_paths  # hidden legacy arg from _normalize_path (list input)
        if not path and not paths:
            return "ERROR: Provide at least one of 'path' (string or list)."
        justification = params.get('justification', '')
        agent_name = self._get_agent_name(kwargs)
        dry_run = params.get('dry_run', False)
        # BUG_0425: forward dry_run only when truthy so a default (dry_run=False) call is
        # byte-identical to pre-BUG_0425 (no dry_run kwarg); dry_run=True still forwards it.
        om_kwargs = {}
        if dry_run:
            om_kwargs['dry_run'] = True
        return self.agent_pool.operation_manager.delete_file(
            path,
            agent_name,
            paths=paths,
            include=params.get('include'),
            justification=justification,
            **om_kwargs,
        )


@register_tool('copy_file', allow_overwrite=True)
class CopyFile(BaseTool):
    """Copy a file or directory — creates timestamped backup before overwriting existing destination."""

    name = 'copy_file'
    description = TOOL_METADATA['copy_file']['description']
    parameters = tool_params(
        properties={
            'source': {**PATH_PROP, 'description': TOOL_METADATA['copy_file']['parameters']['source']},
            'destination': {**PATH_PROP, 'description': TOOL_METADATA['copy_file']['parameters']['destination']},
            'justification': {**JUSTIFICATION_PROP, 'description': 'Why you need to copy this file'},
        },
        required=['source', 'destination'],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    def call(self, params: str, **kwargs) -> str:
        params = self._verify_json_format_args(params)
        source = params['source']
        destination = params['destination']
        justification = params.get('justification', '')
        agent_name = self._get_agent_name(kwargs)
        dry_run = params.get('dry_run', False)
        # BUG_0425: forward dry_run only when truthy so a default (dry_run=False) call is
        # byte-identical to pre-BUG_0425 (no dry_run kwarg); dry_run=True still forwards it.
        om_kwargs = {}
        if dry_run:
            om_kwargs['dry_run'] = True
        return self.agent_pool.operation_manager.copy_file(
            source, destination, agent_name, justification=justification, **om_kwargs)


@register_tool('re_indent', allow_overwrite=True)
class ReIndent(BaseTool):
    """Re-indents a block of code in a file."""

    name = 're_indent'
    description = TOOL_METADATA['re_indent']['description']
    parameters = tool_params(
        properties={
            'path': {
                'type': 'string',
                'description': TOOL_METADATA['re_indent']['parameters']['path']
            },
            'lines': {
                'type': 'string',
                'description': TOOL_METADATA['re_indent']['parameters']['lines']
            },
            'indent': {
                'type': 'integer',
                'description': TOOL_METADATA['re_indent']['parameters']['indent']
            },
            'indent_type': {
                'type': 'string',
                'enum': ['space', 'tab'],
                'description': TOOL_METADATA['re_indent']['parameters']['indent_type']
            },
            'mode': {
                'type': 'string',
                'enum': ['shift', 'min', 'flat', 'convert'],
                'default': 'min',
                'description': TOOL_METADATA['re_indent']['parameters']['mode']
            },
            'justification': {
                'type': 'string',
                'description': 'Why you need to re-indent this file'
            }
        },
        required=['path', 'lines', 'indent', 'indent_type'],
    )

    def __init__(self, cfg=None, **kwargs):
        try:
            super().__init__(cfg)
        except (ValueError, TypeError):
            super().__init__()
        self.agent_pool = kwargs.get('agent_pool')
        self.agent_name = kwargs.get('agent_name')

    def call(self, params: str, **kwargs) -> str:
        try:
            params_json = self._verify_json_format_args(params)
        except ValueError as e:
            return f"ERROR: {e}"
        path = params_json.get('path')
        lines = params_json.get('lines')
        indent = params_json.get('indent')
        type_ = params_json.get('indent_type')
        mode = params_json.get('mode', 'min')
        justification = params_json.get('justification', '')

        if not path:
            return "ERROR: Missing 'path'."
        if lines is None:
            return "ERROR: Missing 'lines' (1-based line range like '1:10')."
        if indent is None:
            return "ERROR: Missing 'indent' (integer value)."
        if not type_:
            return "ERROR: Missing 'indent_type' ('space' or 'tab')."

        # FIX 7: Explicit validation for type_ and mode
        if type_ not in ('space', 'tab'):
            return "ERROR: 'indent_type' must be 'space' or 'tab'."
        VALID_MODES = ('shift', 'min', 'flat', 'convert')
        if mode not in VALID_MODES:
            return f"ERROR: 'mode' must be one of {VALID_MODES}. Got '{mode}'."

        agent_name = self._get_agent_name(kwargs)
        return self.agent_pool.operation_manager.re_indent(
            path=path,
            agent_name=agent_name,
            lines=lines,
            indent=indent,
            indent_type=type_,  # FIX 6: Changed from type= to indent_type=
            mode=mode,
            justification=justification,
        )


def _advertise_dry_run_params() -> None:
    """BUG_0425: add the optional ``dry_run`` boolean to the file-tool schemas.

    Reads the live ``settings.TOOL_DRY_RUN_ENABLED`` handle (monkeypatchable). Kept as a
    function so a test can flip the flag and re-apply without reloading the module. The
    property is never added when the flag is off, so the default schema is unchanged.
    ReIndent is intentionally excluded — its operation_manager.re_indent has no dry_run.
    """
    if not _ac_settings.TOOL_DRY_RUN_ENABLED:
        return
    _node = {'type': 'boolean', 'description': _DRY_RUN_DESC}
    for _cls in (WriteFile, EditFile, DeleteFile, CopyFile):
        _cls.parameters['properties']['dry_run'] = _node


_advertise_dry_run_params()
