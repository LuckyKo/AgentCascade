"""Harvest real text-only assistant turns from session logs for the completion
golden set (draft labels only).

The production mis-fire corpus for the completion classifier is empty (no
recorded judged verdicts), so the gold set is seeded from the judge's *input*
distribution instead: real text-only assistant turns harvested from session
logs. Draft labels are inferred from the surrounding turn context (a following
tool call means the text was an announcement; a following user turn means the
turn ended) and MUST be confirmed by a human before the fixture is treated as
ground truth. Real texts only — nothing synthetic is generated.

Usage:
    python tools/seed_completion_golden.py [--logs-dir DIR] [--out PATH]
        [--completed 12] [--incomplete 8] [--max-chars 6000]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

DRAFT_NOTE = (
    'DRAFT label inferred from surrounding turn context (next record: '
    '{context}); pending human confirmation — not a verified ground-truth label.'
)

# Session logs from the guard's own build sessions are meta-talk about the
# fixture itself; exclude them so the gold set stays representative.
_EXCLUDE_SUBSTRS = ('bug0763', 'judge-guard', 'judge_guard')


def iter_records(path):
    """Yield (1-based index, record dict) for each parseable JSON line."""
    with open(path, encoding='utf-8', errors='replace') as fh:
        for idx, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and 'role' in rec:
                yield idx, rec


def draft_label(records, idx):
    """Draft verdict for the text-only assistant record at ``idx`` (0-based).

    Returns ``(expected_verdict, context)`` or ``(None, '')`` when the
    surrounding context does not support a draft. ``records`` is the parsed
    record list; ``idx`` is the 0-based position of the candidate record.
    """
    rec = records[idx]
    if rec.get('role') != 'assistant' or not (rec.get('content') or '').strip():
        return None, ''
    if rec.get('function_call') or rec.get('tool_calls'):
        return None, ''
    nxt = records[idx + 1] if idx + 1 < len(records) else None
    if nxt is None:
        return None, ''
    if nxt.get('role') == 'assistant' and (nxt.get('function_call') or nxt.get('tool_calls')):
        # Announcement followed by actual tool work: unfinished at the time.
        return 'incomplete', 'tool call'
    if nxt.get('role') == 'user' and len((rec.get('content') or '').strip()) >= 120:
        # Turn ended and the user replied: a final answer, not an announcement.
        return 'completed', 'user turn'
    return None, ''


def _dedupe_key(text):
    return hashlib.sha256(' '.join(text.lower().split())[:200].encode('utf-8')).hexdigest()


def harvest(logs_dir, target_completed=12, target_incomplete=8, max_chars=6000,
            per_file_cap=1):
    """Harvest up to the target counts of real text-only turns, per file cap.

    Returns a list of fixture dicts ordered completed first, then incomplete.
    """
    seen = set()
    buckets = {'completed': [], 'incomplete': []}
    targets = {'completed': target_completed, 'incomplete': target_incomplete}

    # Largest logs first: alphabetical order would fill both quotas from the
    # first agent's cadence logs and leave the gold set unrepresentative.
    paths = sorted(os.listdir(logs_dir),
                   key=lambda p: os.path.getsize(os.path.join(logs_dir, p)),
                   reverse=True)
    for path in paths:
        if not path.endswith('.jsonl'):
            continue
        if any(s in path.lower() for s in _EXCLUDE_SUBSTRS):
            continue
        stem = path[:-len('.jsonl')]
        try:
            records = [rec for _idx, rec in iter_records(os.path.join(logs_dir, path))]
        except OSError:
            continue
        per_file = {'completed': 0, 'incomplete': 0}
        # Prefer substantive completed texts and short announcements.
        candidates = []
        for i, rec in enumerate(records):
            verdict, context = draft_label(records, i)
            if verdict is None:
                continue
            text = (rec.get('content') or '').strip()
            key = _dedupe_key(text)
            if key in seen:
                continue
            candidates.append((verdict, context, i + 1, text, key))
        candidates.sort(key=lambda c: (-len(c[3]) if c[0] == 'completed' else len(c[3])))
        for verdict, context, line_no, text, key in candidates:
            if len(buckets[verdict]) >= targets[verdict]:
                continue
            if per_file[verdict] >= per_file_cap:
                continue
            seen.add(key)
            per_file[verdict] += 1
            buckets[verdict].append({
                'id': '',  # assigned after ordering
                'state_text': text[:max_chars],
                'expected_verdict': verdict,
                'source': f'session_log:{stem}#turn{line_no}',
                'notes': DRAFT_NOTE.format(context=context),
            })
        if all(len(buckets[k]) >= targets[k] for k in targets):
            break

    ordered = buckets['completed'] + buckets['incomplete']
    for n, case in enumerate(ordered, start=1):
        case['id'] = f'cg-{n:03d}'
    return ordered


def main(argv=None):
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--logs-dir', default=os.path.join(
        os.path.dirname(repo_root), 'AgentWorkspace', 'logs'))
    parser.add_argument('--out', default=os.path.join(
        repo_root, 'tests', 'fixtures', 'completion_golden.jsonl'))
    parser.add_argument('--completed', type=int, default=12)
    parser.add_argument('--incomplete', type=int, default=8)
    parser.add_argument('--max-chars', type=int, default=6000)
    args = parser.parse_args(argv)

    cases = harvest(args.logs_dir, target_completed=args.completed,
                    target_incomplete=args.incomplete, max_chars=args.max_chars)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, 'w', encoding='utf-8', newline='\n') as fh:
        for case in cases:
            fh.write(json.dumps(case, ensure_ascii=False) + '\n')
    with open(args.out, 'rb') as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()[:16]
    counts = {v: sum(1 for c in cases if c['expected_verdict'] == v)
              for v in ('completed', 'incomplete')}
    print(f'wrote {len(cases)} cases to {args.out}: {counts}')
    print(f'GOLDEN_SET_HASH = {digest!r}  # sha256(file bytes)[:16]')
    print('Labels are agent drafts pending human confirmation.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
