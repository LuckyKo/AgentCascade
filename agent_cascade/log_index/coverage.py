"""Coverage / staleness derivation over an ``update_index`` result (BUG_0679).

A zero-hit FTS5 search is currently indistinguishable from "the term is absent"
vs "the corpus was never indexed" (BUG_0678 dig hedged this as "partial
negative"). These pure helpers turn the counts ``update_index`` already returns
into a coverage statement a consumer can render, and bound the opt-in
``index_fully`` drain. No DB access lives here: every value is read from the
result dict, so there is no second filesystem walk and no per-surface re-query
(the counts come from the indexer's meta tables in a single pass).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

#: Upper bound on extra ``update_index(full=False)`` passes an ``index_fully``
#: drain may run after the initial pass (BUG_0679). Bounds how long one query can
#: hold the single-writer ``_INDEX_LOCK`` against concurrent writers.
INDEX_FULLY_MAX_EXTRA_PASSES = 3
#: Wall-clock budget shared across all of those extra passes, in seconds. Checked
#: before starting each pass, so a pass may run slightly past the cap — the bound
#: is on the decision to begin another pass, which is what bounds lock contention.
INDEX_FULLY_MAX_WALL_S = 60.0


def format_last_indexed(last_build_ts) -> str:
    """Render ``last_build_ts`` (epoch seconds) as ``YYYY-MM-DDTHH:MM:SSZ``.

    ``'never'`` when the stamp is absent or unusable — a key missing from an
    old/hand-built result dict, a pre-existing DB that predates the timestamp, or
    a non-numeric value. Callers must tolerate absence (see BUG_0679): these
    renderers must not crash on a dict that lacks the key.
    """
    if not last_build_ts:
        return 'never'
    try:
        return datetime.fromtimestamp(float(last_build_ts),
                                      tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except (TypeError, ValueError, OSError, OverflowError):
        return 'never'


def coverage_facts(idx_result) -> dict | None:
    """Derive cumulative per-corpus coverage from an ``update_index`` result.

    Returns a dict ``{'log': {'indexed', 'total', 'pct'}, 'knowledge': {...},
    'last_indexed': str}`` or ``None`` when there is nothing to report. Rules:

    * ``None`` when EVERY corpus total is 0 — an empty corpus (or a scan skipped
      this pass) has no coverage statement worth making, and the consumer drops
      the line entirely rather than print a misleading ``0/0 (0%)``.
    * A corpus with ``total <= 0`` is omitted from the dict (its segment is not
      rendered), so a log-only search shows only ``log`` and vice versa.
    * ``indexed`` is the cumulative file count the index carries (from the
      per-file meta tables), ``total`` is the corpus size; they are DIFFERENT
      quantities from ``*_files_done`` (files reached THIS pass) reported by the
      partial-index note. 100% is NOT a completeness claim — freshness is
      ``last_indexed`` and completeness is the ``*_partial`` flag.
    """
    log_total = idx_result.get('log_files_total', 0)
    knowledge_total = idx_result.get('knowledge_files_total', 0)
    if log_total <= 0 and knowledge_total <= 0:
        return None

    facts: dict = {}
    # `indexed` (cumulative meta rows) can exceed `total` when files vanished
    # and _prune_stale is off, so clamp both the rendered count and pct.
    if log_total > 0:
        indexed = min(idx_result.get('log_indexed_files', 0), log_total)
        facts['log'] = {'indexed': indexed, 'total': log_total,
                        'pct': round(indexed / log_total * 100)}
    if knowledge_total > 0:
        indexed = min(idx_result.get('knowledge_indexed_files', 0), knowledge_total)
        facts['knowledge'] = {'indexed': indexed, 'total': knowledge_total,
                              'pct': round(indexed / knowledge_total * 100)}
    facts['last_indexed'] = format_last_indexed(idx_result.get('last_build_ts'))
    return facts


def drain_index_to_completion(first_result, log_dir, *, update_fn,
                              max_extra_passes=INDEX_FULLY_MAX_EXTRA_PASSES,
                              max_wall_s=INDEX_FULLY_MAX_WALL_S, **update_kwargs):
    """Bounded ``index_fully`` drain: re-run incremental passes until neither
    corpus is partial, or the pass-count / wall-clock cap is hit.

    Each extra pass is an incremental ``update_fn(log_dir, full=False, ...)`` —
    unchanged files fast-skip, only the deferred tail is worked, and every pass
    takes its own ``_INDEX_LOCK`` (no re-entrancy, no manual locking). ``full=True``
    is never used: this drains the remainder, it never rebuilds from scratch.

    ``update_fn`` is passed explicitly (not captured) so callers can thread the
    same reference they already use, and tests can observe/count the extra calls.
    ``update_kwargs`` are forwarded verbatim to each pass (``include_knowledge``
    and the retention args), so the drain widens exactly the corpora the query
    asked for. Returns the last result dict (which may still be partial if the
    cap was reached — the caller renders it as-is, so partial-after-drain is
    visibly incomplete).
    """
    result = first_result
    started = time.monotonic()
    passes = 0
    while result.get('log_partial') or result.get('knowledge_partial'):
        if passes >= max_extra_passes:
            break
        if (time.monotonic() - started) >= max_wall_s:
            break
        result = update_fn(log_dir, full=False, **update_kwargs)
        passes += 1
    return result
