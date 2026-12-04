"""BUG_0478 Phase 3 — one-time migration: snapshot envelopes -> root session files.

Folds every frozen fleet envelope found under ``<log_dir>/snapshots/*.json`` into the
``stack_state`` of its root session manifest (``<log_dir>/sessions/<session_id>.session.json``),
then — only after every embed succeeded — deletes the legacy snapshot layout (including any
``_corrupt/`` quarantine inside it) and the stale bug0476-era subagent manifests that
root-only minting no longer creates.

Usage (dry-run by default; ``--execute`` is the only mode that writes/deletes)::

    python -m agent_cascade.migrate_snapshots_to_session_files
    python -m agent_cascade.migrate_snapshots_to_session_files --log-dir DIR
    python -m agent_cascade.migrate_snapshots_to_session_files --execute

Safety invariants (build plan §5):
- ``*.jsonl`` logs and KV state files are never modified or deleted — the JSONL is the
  message source of truth and the KV is a cache.
- A failed embed aborts the run BEFORE any deletion: both copies (envelope file and
  manifest) survive a failure, and a re-run is idempotent (a manifest that already
  carries a non-empty ``stack_state`` is never overwritten).
- The active-stack pointer (``config/session_state.json``) keeps naming a surviving root:
  a manifest named by it is never deleted.
- Embedding is best-effort per manifest (plan §5.1): a v1 root whose logs/envelopes are
  gone is still upgraded to the current ``schema_version`` with an empty ``stack_state``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent_cascade import snapshot
from agent_cascade.instance_id import get_session_log_dir
from agent_cascade.session_file import (
    SCHEMA_VERSION,
    SessionFile,
    load_session_file,
    session_file_path,
    session_files_dir_for_log_dir,
    write_session_file,
)

# Subagent manifests from the bug0476 era that root-only minting no longer creates.
# The v1 files carry no reliable content signal to tell root from subagent (plan §5.1),
# so they are identified by this marker in the session id — matched by glob, never by
# hard-coded filenames.
_STALE_SUBAGENT_MARKER = 'bug0476'


@dataclass
class _EnvelopeEntry:
    """One parsed envelope file, newest-first ordered by ``created_at``."""

    path: Path
    created_at: float
    env: Optional[snapshot.SnapshotEnvelope]


@dataclass
class _ManifestRecord:
    """One session manifest plus the migration decision taken for it."""

    path: Path
    sf: SessionFile
    action: str = ''          # embed | upgrade | skip | delete | keep
    detail: str = ''
    picked: Optional[_EnvelopeEntry] = field(default=None)


def _parse_envelope_files(snapshots_dir: Path) -> Tuple[List[_EnvelopeEntry], List[str]]:
    """Parse the top-level ``*.json`` envelope files, newest first.

    The ``_corrupt/`` quarantine (a subdir) is deliberately not parsed — those files are
    removed with the snapshots tree, never re-validated. Files that are unreadable or
    fail the structural envelope validation are reported as warnings and dropped.
    """
    entries: List[_EnvelopeEntry] = []
    warnings: List[str] = []
    for path in sorted(snapshots_dir.glob('*.json')):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f'  WARNING: snapshots/{path.name}: unreadable ({exc}); '
                            f'removed with the snapshots tree')
            continue
        try:
            env = snapshot._envelope_from_stack_state(raw, source=f'snapshots/{path.name}')
        except (ValueError, KeyError, TypeError) as exc:
            warnings.append(f'  WARNING: snapshots/{path.name}: invalid envelope ({exc}); '
                            f'removed with the snapshots tree')
            continue
        try:
            created = float(raw.get('created_at') or 0.0)
        except (TypeError, ValueError):
            created = 0.0
        entries.append(_EnvelopeEntry(path=path, created_at=created, env=env))
    entries.sort(key=lambda e: e.created_at, reverse=True)
    return entries, warnings


def _stale_subagent_reason(sf: SessionFile) -> str:
    """Non-empty reason string when this manifest is a stale subagent to retire.

    Criterion (plan §5.1/§5.2): a manifest is a subagent orphan when it carries a
    ``parent_instance`` (root-only minting no longer creates subagent manifests), or
    when its session id carries the bug0476 marker — the v1-era subagent leftovers
    cannot be classified by content. A manifest that already carries an embedded
    ``stack_state`` is a migrated root and is never stale.
    """
    if sf.stack_state:
        return ''
    if sf.parent_instance:
        return f'subagent manifest (parent_instance={sf.parent_instance!r})'
    if _STALE_SUBAGENT_MARKER in sf.session_id.lower():
        return f'stale {_STALE_SUBAGENT_MARKER}-era subagent manifest'
    return ''


def _active_stack_id() -> str:
    """The persisted active-stack pointer, '' when unreadable (guard is best-effort).

    Install-global (config/session_state.json) even when --log-dir points elsewhere:
    the guard can only ever KEEP an extra manifest under an override, never wrongly
    delete the active one, so err-safe by construction.
    """
    try:
        from agent_cascade.session_state_store import load_active_stack_id
        return load_active_stack_id() or ''
    except Exception:  # noqa: BLE001 — a pointer-read failure must not block the migration
        return ''


def _envelope_matches(sf: SessionFile, env: snapshot.SnapshotEnvelope) -> bool:
    """True when ``env`` is the frozen state of ``sf``'s stack.

    Join key: ``env.stack_id`` — the stack's root instance name (or session id).
    This mirrors the production joins exactly: ``snapshot._write_stack_state`` persists
    an envelope to the manifest resolved from ``envelope.stack_id``'s log path, and
    ``snapshot._find_root_session_for_stack`` resolves a stack by ``instance_name ==
    stack_id``. Name/log-based fallbacks are deliberately NOT used: an envelope's
    ``instances`` dict snapshots every live stack member, so member-name or log-basename
    matching would embed the wrong stack into unrelated manifests (observed on the live
    tree: one bug0478-exec-p23 envelope captured Maine/testfixer member logs).
    """
    return bool(env.stack_id) and env.stack_id in (sf.instance_name, sf.session_id)


def _referenced_logs_missing(env: snapshot.SnapshotEnvelope) -> bool:
    """True when any captured log reference no longer exists on disk."""
    for inst in env.instances.values():
        path = (inst.log or {}).get('path')
        if not path or not os.path.exists(str(path)):
            return True
    return False


def _pick_envelope(sf: SessionFile, entries: List[_EnvelopeEntry]) -> Optional[_EnvelopeEntry]:
    """The newest envelope matching ``sf`` that passes the validation chain, else None.

    Validation: structural (done at parse time), then the integrity gate
    (:func:`snapshot.validate_envelope_integrity`) — but only while the referenced logs
    still exist. A manifest whose logs are gone may still be embedded (plan §5.1
    best-effort); an envelope whose logs exist but fail integrity is refused in favour
    of an older candidate.
    """
    for entry in entries:
        if entry.env is None:
            continue
        if not _envelope_matches(sf, entry.env):
            continue
        if not _referenced_logs_missing(entry.env):
            try:
                snapshot.validate_envelope_integrity(entry.env)
            except snapshot.SnapshotIntegrityError as exc:
                print(f'  WARNING: snapshots/{entry.path.name} matches {sf.session_id} '
                      f'but failed integrity ({exc}); trying an older envelope')
                continue
        return entry
    return None


def _rewrite_manifest(rec: _ManifestRecord, sessions_dir: Path, *,
                      stack_state: Optional[dict] = None) -> None:
    """Guard the manifest stem, optionally set ``stack_state``, bump schema, write.

    Canonical-path guard first: refuse to write a stray file when the on-disk stem
    disagrees with ``session_id``. The write is atomic (:func:`write_session_file`).
    """
    canonical = session_file_path(sessions_dir, rec.sf.session_id)
    if canonical != rec.path:
        raise RuntimeError(
            f'manifest stem {rec.path.name!r} differs from session_id '
            f'{rec.sf.session_id!r}; refusing to write a stray file')
    if stack_state is not None:
        rec.sf.stack_state = stack_state
    rec.sf.schema_version = SCHEMA_VERSION
    rec.sf.last_update = datetime.now().isoformat()
    write_session_file(rec.sf, sessions_dir)


def _apply_embed(rec: _ManifestRecord, sessions_dir: Path) -> None:
    """Embed the picked envelope into the manifest and write it atomically."""
    assert rec.picked is not None and rec.picked.env is not None
    _rewrite_manifest(rec, sessions_dir, stack_state=rec.picked.env.to_dict())


def _apply_upgrade(rec: _ManifestRecord, sessions_dir: Path) -> None:
    """Bump a v1 root manifest (no matching envelope) to the current schema version."""
    _rewrite_manifest(rec, sessions_dir)


def _classify(rec: _ManifestRecord, entries: List[_EnvelopeEntry],
              active_id: str) -> None:
    """Decide the action for one manifest (no writes)."""
    sf = rec.sf
    reason = _stale_subagent_reason(sf)
    if reason:
        if active_id and active_id in (sf.session_id, sf.instance_name):
            rec.action = 'keep'
            rec.detail = (f'stale candidate but named by the active-stack pointer '
                          f'({active_id!r})')
        else:
            rec.action = 'delete'
            rec.detail = reason
        return
    if sf.stack_state:
        rec.action = 'skip'
        rec.detail = 'already carries stack_state (idempotent re-run)'
        return
    if entries:
        picked = _pick_envelope(sf, entries)
        if picked is not None:
            rec.action = 'embed'
            rec.picked = picked
            env = picked.env
            rec.detail = (f'<- snapshots/{picked.path.name} '
                          f"(stack_id={env.stack_id!r}, snapshot_id={env.snapshot_id!r})")
            return
    if sf.schema_version < SCHEMA_VERSION:
        rec.action = 'upgrade'
        rec.detail = (f'v{sf.schema_version} root, no matching envelope -> '
                      f'schema_version {SCHEMA_VERSION}, stack_state stays empty')
        return
    rec.action = 'skip'
    rec.detail = f'already at schema_version {sf.schema_version}'


def _summary_line(rec: _ManifestRecord, execute: bool) -> str:
    verb = rec.action.upper()
    if not execute and rec.action in ('embed', 'upgrade', 'delete'):
        verb = f'WOULD {verb}'
    return f'  {verb:<14} {rec.sf.session_id}  {rec.detail}'


def run(log_dir: Path, *, execute: bool) -> int:
    """Migrate one log dir. Returns the process exit code (0 = success)."""
    log_dir = Path(log_dir)
    sessions_dir = session_files_dir_for_log_dir(log_dir)
    snapshots_dir = log_dir / 'snapshots'
    mode = 'EXECUTE' if execute else 'DRY-RUN'
    print(f'[{mode}] migrating snapshots under {log_dir}')

    # 1. Load every session manifest (fail-soft: unreadable files are left untouched).
    records: List[_ManifestRecord] = []
    if sessions_dir.is_dir():
        for path in sorted(sessions_dir.glob('*.session.json')):
            sf = load_session_file(path)
            if sf is None:
                print(f'  WARNING: unreadable manifest {path.name} — left untouched')
                continue
            records.append(_ManifestRecord(path=path, sf=sf))
    else:
        print(f'  WARNING: no sessions dir at {sessions_dir}')

    # 2. Parse the envelope files once, newest first.
    entries: List[_EnvelopeEntry] = []
    if snapshots_dir.is_dir():
        entries, warnings = _parse_envelope_files(snapshots_dir)
        for line in warnings:
            print(line)
    else:
        print(f'  (no snapshots dir at {snapshots_dir})')

    # 3. Classify every manifest.
    active_id = _active_stack_id()
    for rec in records:
        _classify(rec, entries, active_id)

    if not execute:
        for rec in records:
            print(_summary_line(rec, execute))
        if not records and snapshots_dir.is_dir():
            print('  WARNING: no session manifests found — the snapshots tree is left '
                  'in place (nothing to migrate into)')
        print(f'[DRY-RUN] {len(records)} manifest(s) considered; no writes, no deletions')
        return 0

    # 4. Apply embeds/upgrades. ANY failure aborts before any deletion — both copies
    #    survive and the run is safe to repeat.
    for rec in records:
        if rec.action not in ('embed', 'upgrade'):
            print(_summary_line(rec, execute))
            continue
        try:
            if rec.action == 'embed':
                _apply_embed(rec, sessions_dir)
            else:
                _apply_upgrade(rec, sessions_dir)
        except Exception as exc:  # noqa: BLE001 — one bad manifest must not delete anything
            print(_summary_line(rec, execute))
            print(f'  ERROR: {rec.action} failed for {rec.sf.session_id}: {exc}')
            print('  ABORT: no deletions performed; both copies survive. '
                  'Fix the cause and re-run (idempotent).')
            return 1
        print(_summary_line(rec, execute))

    # 5. All embeds succeeded — delete the legacy layout (plan §5.2 ordering).
    deleted = 0
    if snapshots_dir.is_dir():
        try:
            shutil.rmtree(snapshots_dir)   # includes any _corrupt/ quarantine inside
        except OSError as exc:
            print(f'  ERROR: could not remove snapshots tree {snapshots_dir}: {exc}')
            return 1
        deleted += 1
        print(f'  {'DELETE':<14} snapshots tree: {snapshots_dir} (incl. any _corrupt/)')
    for rec in records:
        if rec.action != 'delete':
            continue
        try:
            rec.path.unlink()
        except OSError as exc:
            print(f'  ERROR: could not remove manifest {rec.path.name}: {exc}')
            return 1
        deleted += 1
        print(f'  {'DELETE':<14} {rec.sf.session_id}  {rec.detail}')

    counts: Dict[str, int] = {}
    for rec in records:
        counts[rec.action] = counts.get(rec.action, 0) + 1
    print(f'[EXECUTE] done: embedded={counts.get('embed', 0)}, '
          f'upgraded={counts.get('upgrade', 0)}, skipped={counts.get('skip', 0)}, '
          f'kept={counts.get('keep', 0)}, deleted_manifests={counts.get('delete', 0)}, '
          f'deleted_snapshots_trees={deleted}')
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m agent_cascade.migrate_snapshots_to_session_files',
        description='One-time BUG_0478 migration: fold <log_dir>/snapshots/*.json '
                    'envelopes into the root session files, then remove the legacy layout.',
    )
    parser.add_argument(
        '--log-dir', default=None,
        help='session log dir to migrate (default: the instance-aware dir from '
             'agent_cascade.instance_id.get_session_log_dir(None), i.e. <workspace>/logs)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true',
                      help='report only, write nothing (the default)')
    mode.add_argument('--execute', action='store_true',
                      help='perform the embeds and deletions')
    args = parser.parse_args(argv)
    log_dir = Path(args.log_dir) if args.log_dir else get_session_log_dir(None)
    return run(Path(log_dir), execute=args.execute)


if __name__ == '__main__':
    sys.exit(main())
