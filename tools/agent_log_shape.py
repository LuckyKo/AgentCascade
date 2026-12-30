"""Read-only census of assistant message shapes in session logs.

Walks a bounded set of ``*.jsonl`` session logs and classifies every
assistant-role message by content/tool shape, so eval/benchmarking work
that seeds a gold set from real inputs can size a corpus without
re-hand-writing the same JSONL census each time.

Shapes
------
- ``text-only``     -- non-empty string ``content`` and no tool call in
  ``function_call``, ``tool_calls`` or ``extra.tool_calls``.
- ``tool-calling``  -- a tool call is present in any of those slots.
- ``reasoning-only``-- ``content == ''`` with truthy ``reasoning_content``.
- ``other``         -- everything else (empty content without reasoning,
  non-string content, non-dict messages, ...).

Budgets (all mandatory, file-granular): files larger than
``max_file_bytes`` are skipped, the cumulative size of scanned files is
capped by ``max_total_bytes`` (the scan truncates and reports it),
payload rows are capped by ``max_payload``, and payload ``content`` is
truncated to ``char_cap`` characters. Malformed JSONL lines are counted
and skipped, never fatal. Nothing is written except the optional
payload output file selected with ``--payload``.

Usage:
    python -m tools.agent_log_shape <dir|file...> [--shape X]
        [--payload OUT.jsonl] [--char-cap N] [--max-file-mb N]
        [--max-total-mb N] [--max-payload N]

Exit status: 0 on success (including a truncated scan), 2 on usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

#: Shape labels, in the order counts are reported.
SHAPES = ('text-only', 'tool-calling', 'reasoning-only', 'other')

DEFAULT_MAX_FILE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024
DEFAULT_CHAR_CAP = 6000
# Payload rows are bounded even though the census itself is not: a full
# corpus can hold far more assistant turns than a seed set should emit.
DEFAULT_MAX_PAYLOAD = 10000


def _has_tool_call(msg: dict) -> bool:
    if msg.get('function_call') or msg.get('tool_calls'):
        return True
    extra = msg.get('extra')
    return isinstance(extra, dict) and bool(extra.get('tool_calls'))


def classify_shape(msg) -> str:
    """Return the shape label for one message dict.

    Pure predicate; never raises on non-dicts or missing keys. Tool-call
    presence wins over the content shapes, so a message carrying both
    text and a tool call is ``tool-calling``.
    """
    if not isinstance(msg, dict):
        return 'other'
    if _has_tool_call(msg):
        return 'tool-calling'
    content = msg.get('content')
    if content == '' and msg.get('reasoning_content'):
        return 'reasoning-only'
    if isinstance(content, str) and content != '':
        return 'text-only'
    return 'other'


def _expand_paths(paths) -> tuple[list[Path], bool]:
    """Expand dirs (top-level ``*.jsonl`` only) and files, sorted.

    Returns ``(files, had_bad_path)``; de-duplicated by absolute path.
    Directories are expanded non-recursively so a stray recursive glob
    over a workspace root cannot stall the scan.
    """
    seen: set[str] = set()
    files: list[Path] = []
    bad = False
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            candidates = sorted(path.glob('*.jsonl'), key=lambda p: p.name)
        elif path.is_file():
            candidates = [path]
        else:
            bad = True
            continue
        for candidate in candidates:
            key = str(candidate.resolve())
            if key not in seen:
                seen.add(key)
                files.append(candidate)
    files.sort(key=lambda p: str(p))
    return files, bad


def _payload_row(record, label, path, line_no, char_cap):
    content = record.get('content')
    return {
        'role': 'assistant',
        'shape': label,
        'content': (content[:char_cap]
                    if isinstance(content, str) else ''),
        'source': f'{path.stem}#{line_no}',
    }


def scan_logs(paths, *, max_file_bytes=DEFAULT_MAX_FILE_BYTES,
              max_total_bytes=DEFAULT_MAX_TOTAL_BYTES,
              max_payload=DEFAULT_MAX_PAYLOAD, char_cap=DEFAULT_CHAR_CAP,
              shape=None):
    """Scan ``paths`` (files or dirs) and census assistant message shapes.

    ``shape``, when given, filters only the returned payload rows; the
    counts always cover every shape. Returns a JSON-serializable dict::

        {
          'counts': {'text-only': n, 'tool-calling': n,
                     'reasoning-only': n, 'other': n},
          'payload': [{'role', 'shape', 'content', 'source'}, ...],
          'files_scanned': n, 'files_skipped_oversized': n,
          'files_unreadable': n, 'bytes_scanned': n, 'truncated': bool,
          'malformed_lines': n, 'payload_truncated': bool,
        }

    ``bytes_scanned`` sums the on-disk sizes of files actually scanned;
    the total budget is applied per file: the first file that would
    exceed it ends the scan (``truncated`` is set, later files unseen).
    """
    if max_file_bytes < 0 or max_total_bytes < 0 or max_payload < 0 or char_cap < 0:
        raise ValueError('budgets and char_cap must be >= 0')
    if shape is not None and shape not in SHAPES:
        raise ValueError(f'unknown shape: {shape!r}')

    files, _bad = _expand_paths(paths)
    return _scan_files(
        files,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
        max_payload=max_payload,
        char_cap=char_cap,
        shape=shape,
    )


def _scan_files(files, *, max_file_bytes, max_total_bytes, max_payload,
                char_cap, shape):
    """Scan already-expanded ``files``; see :func:`scan_logs` for semantics."""
    counts = {name: 0 for name in SHAPES}
    payload: list[dict] = []
    bytes_scanned = 0
    truncated = False
    payload_truncated = False
    files_scanned = 0
    files_skipped_oversized = 0
    files_unreadable = 0
    malformed_lines = 0

    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            files_unreadable += 1
            continue
        if size > max_file_bytes:
            files_skipped_oversized += 1
            continue
        if bytes_scanned + size > max_total_bytes:
            truncated = True
            break
        bytes_scanned += size
        files_scanned += 1
        try:
            handle = path.open(encoding='utf-8', errors='replace')
        except OSError:
            files_unreadable += 1
            continue
        with handle:
            for line_no, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if not isinstance(record, dict):
                    malformed_lines += 1
                    continue
                if record.get('role') != 'assistant':
                    continue
                label = classify_shape(record)
                counts[label] += 1
                if shape is not None and label != shape:
                    continue
                if len(payload) >= max_payload:
                    payload_truncated = True
                    continue
                payload.append(_payload_row(record, label, path, line_no, char_cap))
    return {
        'counts': counts,
        'payload': payload,
        'files_scanned': files_scanned,
        'files_skipped_oversized': files_skipped_oversized,
        'files_unreadable': files_unreadable,
        'bytes_scanned': bytes_scanned,
        'truncated': truncated,
        'malformed_lines': malformed_lines,
        'payload_truncated': payload_truncated,
    }


def _positive(value: str, name: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{name} must be a number')
    if number <= 0:
        raise argparse.ArgumentTypeError(f'{name} must be > 0')
    return number


def _non_negative_int(value: str, name: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{name} must be an integer')
    if number < 0:
        raise argparse.ArgumentTypeError(f'{name} must be >= 0')
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m tools.agent_log_shape',
        description='Census assistant message shapes in session logs (read-only).',
    )
    parser.add_argument('paths', nargs='+', metavar='DIR|FILE',
                        help='log directories (top-level *.jsonl) or log files')
    parser.add_argument('--shape', choices=SHAPES, default=None,
                        help='restrict payload rows to this shape (counts still cover all)')
    parser.add_argument('--payload', metavar='OUT.jsonl', default=None,
                        help='write payload rows as JSONL to this file')
    parser.add_argument('--char-cap', type=lambda v: _non_negative_int(v, '--char-cap'),
                        default=DEFAULT_CHAR_CAP,
                        help=f'max characters of content per payload row (default {DEFAULT_CHAR_CAP})')
    parser.add_argument('--max-file-mb', type=lambda v: _positive(v, '--max-file-mb'),
                        default=DEFAULT_MAX_FILE_BYTES / (1024 * 1024),
                        help='skip files larger than this (MiB, default 32)')
    parser.add_argument('--max-total-mb', type=lambda v: _positive(v, '--max-total-mb'),
                        default=DEFAULT_MAX_TOTAL_BYTES / (1024 * 1024),
                        help='total scanned bytes budget (MiB, default 256)')
    parser.add_argument('--max-payload', type=lambda v: _non_negative_int(v, '--max-payload'),
                        default=DEFAULT_MAX_PAYLOAD,
                        help=f'max payload rows emitted (default {DEFAULT_MAX_PAYLOAD})')
    return parser


def _print_summary(result) -> None:
    for name in SHAPES:
        print(f'{name}: {result['counts'][name]}')
    print(f'files_scanned: {result['files_scanned']}')
    print(f'files_skipped_oversized: {result['files_skipped_oversized']}')
    print(f'files_unreadable: {result['files_unreadable']}')
    print(f'bytes_scanned: {result['bytes_scanned']}')
    print(f'malformed_lines: {result['malformed_lines']}')
    print(f'truncated: {str(result['truncated']).lower()}')
    print(f'payload_rows: {len(result['payload'])}')
    print(f'payload_truncated: {str(result['payload_truncated']).lower()}')


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    files, bad = _expand_paths(args.paths)
    if bad or not files:
        parser.error('at least one existing file or directory is required')
    result = _scan_files(
        files,
        max_file_bytes=int(args.max_file_mb * 1024 * 1024),
        max_total_bytes=int(args.max_total_mb * 1024 * 1024),
        max_payload=args.max_payload,
        char_cap=args.char_cap,
        shape=args.shape,
    )
    if args.payload:
        with open(args.payload, 'w', encoding='utf-8') as handle:
            for row in result['payload']:
                handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    _print_summary(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
