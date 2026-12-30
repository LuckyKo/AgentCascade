"""MemoryHintManager — async orchestration for the memory-hint feature.

One low-priority **daemon** worker thread consumes a job queue and, on a strong
match (1–4 memories past the adaptive floor, not already read, not recently
hinted), delivers a hint via ``_queue_tool_warning`` onto the instance's
existing ``_tool_warnings`` queue (plan §1.3). There is **NO USER-message
injection** — the hint rides the normal tool-result drain and is dropped if no
tool result ever follows (plan §0 / R1).

The gate is a self-calibrating *specificity* check, not a fixed threshold:
``top1 < floor`` → skip (no signal), ``top1 - top2 < GAP`` → skip (diffuse tie),
more than ``MAX_HINTS_PER_TURN`` docs at/above the floor → skip (noise). The
floor is an EWMA of per-turn top-1 scores (bounded below by ``FLOOR_MIN``);
the ``memory_hint_threshold`` setting is an optional override that can only
RAISE the floor (0 = pure adaptive behavior). The skill sub-pipeline has its OWN
independently calibrated floor (``SKILL_FLOOR_*``); it never reads or writes the
memory cosine floor.

The main loop never blocks: ``submit()`` is a non-blocking put of a small dict.
All matching + I/O happens in the background thread. Any exception anywhere in
this path is swallowed (best-effort, logged at debug) — hints are non-critical.
"""

import queue
import random
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from agent_cascade.log import logger
from agent_cascade import settings
from agent_cascade.settings import (SKILL_MATCH_THRESHOLD, MAX_AUTO_SKILLS_PER_CALL,
                                    SKILL_HINT_ENTRY_COOLDOWN_SECONDS,
                                    SKILL_PRECISION_WEIGHT, SKILL_PRECISION_K,
                                    SKILL_PRECISION_FLOOR,
                                    SKILL_BANDIT_WEIGHT, SKILL_BANDIT_CONTROLLER,
                                    SKILL_BANDIT_PRIOR_MASS,
                                    SKILL_BANDIT_TARGET_FIRE, SKILL_BANDIT_GAIN,
                                     SKILL_BANDIT_THETA_MAX, SKILL_CONVERSION_METRIC,
                                     MEMORY_BANDIT_WEIGHT, MEMORY_BANDIT_PRIOR_MASS,
                                     MEMORY_BANDIT_TARGET_FIRE, MEMORY_BANDIT_GAIN,
                                     MEMORY_BANDIT_THETA_MAX, MEMORY_BANDIT_M_FLOOR)

from .handle import HintHandle
from .matcher import MemoryMatcher
from .skill_gate import describe_dropped, filter_stopword_only_names
from .vault import VaultIndex, discover_vaults

# Cooldown (seconds) before the same memory may be re-hinted to an instance.
# This is now a UI setting (``memory_hint_cooldown_seconds``); this constant is
# only the fallback default when the setting is absent/invalid.
HINT_COOLDOWN_SECONDS = 600.0

# NOTE: this worker thread's stack size is set process-wide by AgentPool.__init__ via
# threading.stack_size() (see BACKGROUND_THREAD_STACKSIZE in pool/core.py) before the
# thread is created — Windows' 32KB default is too small for the deep C-extension chains
# this worker runs, and a 32KB thread overflowing its stack kills the process with an
# uncatchable hard access violation. No per-thread kwarg exists for this.

# A job older than this (monotonic seconds) is dropped on drain so we never hint
# a turn the agent has long since passed (plan §4.3).
JOB_TTL_SECONDS = 30.0

# Noise gate: more than this many strong matches means the query is too generic;
# skip rather than spam (plan §8 noise gate / R2).
MAX_HINTS_PER_TURN = 4

# Per-entry text cap inside a hint, for readability. Internal constant — NOT a
# UI setting (the user-facing knob is ``memory_hint_max_entries``, which caps the
# NUMBER of entries listed, not their length). Sized so ABSOLUTE display paths
# survive the clip: a Windows vault path like
# ``N:\work\WD\AgentWorkspace\.agent_lessons\xxx.md`` is ~55 chars, plus any
# subdirs. Current value 256 (raised from the original 120 when entries switched
# from bare rel_paths to absolute display paths — see :meth:`MemoryHintManager._display_path`).
HINT_ENTRY_MAX_CHARS = 256

# ── Self-calibrating gate constants ─────────────────────────────────────────
# These were TUNED empirically from a ~47-sample labeled replay of real agent
# queries through the actual matcher against the real vault index (precision
# ≈ 1.0 at a ~9–11% fire rate), NOT derived from first principles. Re-tune
# when the vault or the query mix shifts materially. See
# plans/memory_hint_TUNING.md for the measurement methodology.
#
# GAP: minimum top1 − top2 separation for a "single clear winner". A diffuse
# multi-topic query has top1 ≈ top2 (gap < GAP) and is skipped as ambiguous.
GAP = 0.03
# FLOOR_SEED: initial value of the adaptive floor before any turns are seen.
FLOOR_SEED = 0.20
# FLOOR_MIN: hard lower bound for the EWMA floor — the signal check must never
# degenerate into "any non-zero score fires".
FLOOR_MIN = 0.12
# EWMA_ALPHA: per-turn learning rate for the adaptive floor (floor ← α·top1 +
# (1−α)·floor). Small on purpose: the floor tracks the corpus's own score
# distribution slowly and must not chase a single spike.
EWMA_ALPHA = 0.05

# ── Skill-hint gate (feature: skills-in-memory-hints) ───────────────────────
# INDEPENDENT of the memory cosine floor (plan §D1): skill scores are
# coverage-normalized IDF (a different scale than TF-IDF cosine) — never mix them,
# and never reuse GAP / FLOOR_* / _floor_lock from the memory pipeline above.
#
# BUG_0041: a FIXED floor is structurally incompatible with the G+C3 scorer. That
# scorer's denominator is the query's IN-VOCABULARY IDF MASS
# (matcher.py: `total = sum(self._idf.get(kw, 0.0) for kw in query_tokens) * wmax`),
# so the score decays as more in-vocab terms enter the query while a constant floor
# does not move. Measured against the real 222-skill corpus:
#   33 chars → 0.317, 127 → 0.141, 488 → 0.081, 1000 → 0.066
# — only small-in-vocab-mass queries cleared 0.15, so the gate almost never fired on
# real agent turns.
#
# WORKAROUND (not the root-cause fix): mirror the memory pipeline's self-calibrating
# EWMA floor, but (a) feed it a LENGTH-CORRECTED score so the EWMA does not merely
# average over the bimodal length distribution, (b) use a RELATIVE noise gate evaluated
# AFTER cooldown/loaded dedup, and (c) keep an ABSOLUTE junk guard so no amount of floor
# decay can admit the junk band. The root cause is the length-dependent denominator in
# matcher.py (`score / total`, where total = in-vocab IDF mass). Fixing that would change
# match() for every caller (scan_skills, AUTO-mode call_agent, skill advisor), so this
# instead bounds the symptom in the hint gate. Future work: normalize the denominator
# and retire SKILL_REF_TOKENS / SKILL_FLOOR_* entirely.
#
# SKILL_HINT_MIN_SCORE is retained for BACKWARDS COMPAT ONLY (existing exports +
# test_skill_gate_constants_reuse_settings). It is NOT the gate any more and must not
# be read as one. The env var SKILL_MATCH_THRESHOLD reaches only this constant (AUTO
# mode and existing exports) — it does NOT influence the hint gate's adaptive behavior.
SKILL_HINT_MIN_SCORE = SKILL_MATCH_THRESHOLD      # 0.15 — nominal AUTO-mode score; NOT the gate
SKILL_HINT_MAX_ENTRIES = MAX_AUTO_SKILLS_PER_CALL # 3    — max skills listed (plan §D3)

# Skill adaptive-floor constants (BUG_0041). TUNED for the G+C3 scale — these are
# NOT the memory cosine constants and must never be shared with them.
#
# SKILL_FLOOR_SEED is THE tuned constant, not a placeholder. The floor is in-memory
# only (never persisted) and converges in ~20 turns, but most agent sessions are
# SHORTER than that — so for the whole life of a typical session the operating point
# is the seed. It is validated by a SEED-ONLY replay (verification V1), because no
# amount of EWMA convergence rescues a bad seed.
SKILL_FLOOR_SEED = 0.055   # operating point for sessions that never converge
SKILL_FLOOR_MIN = 0.035    # hard lower bound (applied at read time only)
SKILL_EWMA_ALPHA = 0.05    # per-turn learning rate: floor ← α·norm + (1−α)·floor
# SKILL_REF_TOKENS: the in-vocab token count at which the length correction reaches
# 1.0. See _update_skill_floor docstring for the full length-correction rationale.
SKILL_REF_TOKENS = 40
# SKILL_HINT_NOISE_RATIO: fraction of matched skills that may survive dedup before
# the query is judged generic. Relative, not absolute, because `matches` is capped at
# _TOP_K = 10 (matcher.py:238) — an absolute cap silently re-suppresses high-in-vocab
# queries, which is the very class this fix enables. Final threshold is
# max(SKILL_HINT_MAX_ENTRIES, len(matches) * SKILL_HINT_NOISE_RATIO).
SKILL_HINT_NOISE_RATIO = 0.6
# SKILL_JUNK_MIN: ABSOLUTE, non-adaptive guard on top1. The adaptive floor can decay
# toward the junk band (matcher.match() returns up to 10 results for any query sharing
# ≥2 in-vocab terms — _MIN_MATCHED_TERMS = 2), and cooldown is per-skill-name, so a
# rotating junk suggestion set is fully compatible with a 0.035 floor + a finite
# entry cooldown. This one comparison bounds the worst case regardless of EWMA state.
SKILL_JUNK_MIN = 0.0375   # pinned literal; was derived from SKILL_HINT_MIN_SCORE * 0.25
# SKILL_HINT_ENTRY_COOLDOWN_SECONDS (BUG_0233) lives in agent_cascade.settings — it is a
# user-tunable knob (AGENT_CASCADE_SKILL_HINT_ENTRY_COOLDOWN_SECONDS), applied here as
# max(memory_hint_cooldown_seconds, that) so a low memory-re-read cooldown can never
# turn skill suggestions into per-turn spam.

# BUG_0469: recency bar for the relevance/recency auto-load gate (ON path only). A skill
# with a below-band relevance score is still auto-loaded once its session hint-count
# reaches this (lower than skill_autoload_threshold) OR-bar. Fixed constant, NOT a new
# user knob — a follow-up could promote it to a per-instance turn-ring-buffer for true
# windowed recency (plan §2.5); until then it reuses the cumulative session count.
REPEAT_BAR = 2



# BUG_0284 (observability): structured counter for the BUG_0263 skill auto-load
# safety-net. Prior to this, an auto-load that did NOT land was logged at INFO
# (manager.py `_maybe_autoload_skills`), i.e. invisible in production telemetry,
# so a silently-failing force-load looked identical to "the safety-net never
# fired". In-memory only (per-process, never persisted) — same lifecycle as the
# adaptive floors above. The keys are exhaustive and mutually exclusive over the
# observable outcome of `AgentPool.inject_skill` as seen from here: a 'failed'
# status is split into `disabled` (the skill IS currently disabled) vs
# `skill_not_found` — the CATCH-ALL for every other 'failed', NOT only
# load_full_instructions returning None: inject_skill also returns 'failed' for
# a missing skill_manager, a missing instance, and a load_full_instructions
# error it swallows internally (pool/core.py:778-804). An exception that
# PROPAGATES out of inject_skill maps to `exception`; because inject_skill's own
# try/except converts load-time failures to 'failed', `exception` only fires for
# post-load errors (enable_skill/enqueue_message/record_skills_loaded), so a
# zero there is NOT itself evidence the safety-net is healthy. A success
# ('loaded'/'already_loaded') increments nothing, so an unchanged 0 with rising
# hint counts is itself the signal that the failure is UPSTREAM of inject_skill
# (e.g. a stale `loaded` snapshot) — the open question BUG_0284 asks. Guarded by
# a lock because tests may drive _process_job from multiple threads even though
# the production worker is single-threaded.
skill_autoload_failed_by_reason: Dict[str, int] = {
    'skill_not_found': 0,
    'disabled': 0,
    'exception': 0,
}
_AUTOLOAD_FAILURE_LOCK = threading.Lock()

# ── Skill-hint→load CONVERSION ledger (tier7-skill-hint-load-conversion, top-1) ──
# Purely ADDITIVE / OBSERVABILITY-ONLY: records, per (instance, skill), the first-hint
# turn, a running total-hints, and the first-observed-loaded turn, so a periodic summary
# can report "loads within N turns / total hints" — the conversion signal the open-loop
# matcher lacks (a skill hinted 1–2× that never loads is pure context noise today).
# Gated by SKILL_CONVERSION_METRIC (default OFF ⇒ the ledger is never touched ⇒ zero
# overhead, byte-identical deploy). It NEVER feeds back into hinting, thresholds, the
# bandit, or hint emission. Guarded by a lock because tests may drive _process_job from
# multiple threads even though the production worker is single-threaded.
_CONVERSION_LEDGER_LOCK = threading.Lock()
# instance_name -> skill_lower -> {'first_hint_turn': Optional[int], 'total_hints': int,
#                                  'load_turn': Optional[int], 'loaded': bool}
_CONVERSION_LEDGER: Dict[str, Dict[str, dict]] = {}
_CONVERSION_EVENTS = 0          # running count of recorded hint events
_CONVERSION_SUMMARY_EVERY = 50  # emit a conversion summary every N recorded hint events
_CONVERSION_WINDOW_TURNS = 3    # "within N turns" window for the summary


def _bandit_posterior(loads: int, hints: int, pbar: float, m0: float) -> tuple:
    """Beta posterior ``(a, b)`` for a skill from its ledger pair (plan §2.1).

    ``successes`` are CLIPPED to trials: ``s = min(loads, hints)``. ``loads`` is the
    ``agent_selected_loads`` subset (deliberate ``load_skill`` / explicit-list loads only —
    the feeders no longer pass the ``total_loads`` superset, BUG_0356). The clip is kept
    defensively: it is a no-op once ``agent_selected_loads ≤ hints`` and guards against any
    future superset regression that would make ``hints - loads`` go negative (a malformed
    Beta with ``b < 0``; observed on-disk: loads≈205 / hints=73).
    With the clip ``b = m0·(1−p̄) + (hints − s) ≥ m0·(1−p̄) ≥ 0`` (degenerate ``b = 0`` only
    when ``p̄ = 1.0`` and loads ≥ hints, where ``_sample_beta`` returns the posterior mean).

    The prior is the base-rate-centred informed prior with mass ``m0``: a never-seen skill
    (loads=hints=0) gets ``(m0·p̄, m0·(1−p̄))`` → posterior mean ``p̄`` (eligible), NOT 0.5,
    which is what keeps dormancy from mass-spamming the head (plan §5.3).
    """
    s = loads if loads < hints else hints          # successes = min(L, H), clipped to trials
    f = hints - s                                  # failures (≥ 0 by construction)
    return (m0 * pbar + s, m0 * (1.0 - pbar) + f)


class MemoryHintManager:
    """Owns the daemon worker, job queue, vault indexes and hint delivery."""

    def __init__(self, pool):
        self._pool = pool
        self._job_queue: 'queue.Queue' = queue.Queue()
        # Per-instance most-recent-wins pending set (authoritative; the Queue is
        # only transport). Guarded by _pending_lock.
        self._pending: Dict[str, dict] = {}
        # Per-instance monotonically-increasing generation counter. Each submit()
        # bumps it and stamps the job with the new value; the worker drops any popped
        # job whose generation no longer matches (a newer submit replaced it). This is
        # what makes most-recent-wins real — queue.Queue can't remove arbitrary items,
        # so stale duplicates are tolerated in transport and filtered here. Guarded by
        # _pending_lock.
        self._generation: Dict[str, int] = {}
        self._pending_lock = threading.Lock()

        self._matcher = MemoryMatcher()
        self._vault_indexes: Dict[Path, VaultIndex] = {}
        # rel_path -> hub cluster slug(s) for hinted-leaf breadcrumbs (Feature B).
        # Rebuilt in full under _index_lock on every rescan_vaults(); a worker only
        # reads it via .get() (never iterates), so a rebind between rescan and render
        # can only make a breadcrumb one rescan late — display-only, never a crash.
        # Multi-hub: a leaf in >=2 clusters maps to a list of slugs (additive).
        self._hubs: Dict[str, List[str]] = {}
        # rel → vault root, for absolute hint paths / sidecar routing. Rebuilt in
        # full under _index_lock on every rescan; read via .get() only, same
        # display-only discipline as _hubs above.
        self._vault_of: Dict[str, Path] = {}
        self._index_lock = threading.RLock()

        # Adaptive signal floor: EWMA of per-turn top-1 scores (in-memory only —
        # intentionally NOT persisted; a fresh process re-seeds and re-calibrates).
        # Guarded by _floor_lock because tests may drive _process_job from multiple
        # threads even though the production worker is single-threaded.
        self._adaptive_floor = FLOOR_SEED
        self._floor_lock = threading.Lock()

        # Adaptive SKILL signal floor (BUG_0041). SEPARATE state + lock from the
        # memory cosine floor above: the two pipelines score on different measures
        # (TF-IDF cosine vs coverage-normalized in-vocab IDF) and must never share a
        # threshold. In-memory only (re-seeds per process), exactly like the memory floor.
        self._skill_adaptive_floor = SKILL_FLOOR_SEED
        self._skill_floor_lock = threading.Lock()

        # Self-adapting skill-hint bandit (Thompson Sampling) — IN-MEMORY ONLY, re-seeds
        # per process, exactly like the skill EWMA floor above: never persisted, recomputed
        # from the durable ledger on boot. These drive the value re-rank that replaces Gate-4.
        self._skill_bandit_bar = 0.0            # θ_min admission bar; 0.0 = admit-all = safe seed
        self._skill_fire_p = SKILL_BANDIT_TARGET_FIRE   # EWMA of fired-indicator, seeded at target
        self._skill_bandit_pbar = None          # cached base-rate p̄; None = not yet derived
        self._skill_bandit_lock = threading.Lock()
        self._skill_bandit_rng = random.Random()        # per-instance sampler (drawn under the bandit lock)
        # Memory-hint bandit state (BUG_0317) — mirrors the skill bandit above. In-memory,
        # never persisted (re-seeds per process), like the fire-rate controller.
        self._memory_bandit_bar = 0.0               # θ_min admission bar; 0.0 = admit-all = safe seed
        self._memory_fire_p = MEMORY_BANDIT_TARGET_FIRE   # EWMA of fired-indicator, seeded at target
        self._memory_bandit_pbar = None             # cached base-rate p̄ over lesson ledger; None = not yet derived
        self._memory_bandit_lock = threading.Lock()  # guards bandit state + the merged lesson mirror
        self._memory_stats = {}                     # merged in-memory lesson ledger mirror (rel → {reads, hints})
        self._memory_stats_ready = False            # mirror seeded flag; rescan_vaults / first weight>0 clears it

        # BUG_0382 delivery-mode counters (in-memory, re-seed per process — like the
        # bandit state above). 'inline' = same-turn SYSTEM note claimed at the post-Phase-4
        # peek (engine increments); 'deferred' = turn-B tool-warning delivery (the worker's
        # _deliver increments, covering BOTH the legacy non-inline path and the inline
        # peek-abandoned path, since every _deliver call rides the deferred/turn-B queue).
        # Plain int += only: a rare lost increment on a telemetry counter is acceptable and
        # avoids a new lock on the hot delivery path.
        self._inline_delivered = 0
        self._deferred_delivered = 0

        # BUG_0416 delivery-surfacing counters (same plain-int, in-memory convention):
        # _hint_queued     = _deliver attempts whose queue-land actually succeeded
        #                    (_queue_tool_warning returned True) — distinct from the
        #                    _deferred_delivered ATTEMPT counter above, which is NOT proof
        #                    the hint reached the model.
        # _hint_stale_dropped = jobs dropped by the most-recent-wins generation filter in
        #                    _run (intended behavior; counted for observability only).
        # _hint_drained_into_result = drain windows that surfaced a [MEMORY HINT] into model
        #                    context; incremented by compression/handler on the manager
        #                    (the only counter that proves a hint actually reached the model).
        self._hint_queued = 0
        self._hint_stale_dropped = 0
        self._hint_drained_into_result = 0

        # BUG_0469 Option A: transient per-turn per-skill relevance scores from the LAST
        # _match_skills_for_hint call ({name: score}, score ∈ [0,1]). Read by _process_job
        # immediately after the call and threaded into _maybe_autoload_skills' relevance gate.
        # Safe as a plain attribute (no lock): the production worker is single-threaded (one
        # _run daemon pops jobs serially), so write-then-read never interleaves across jobs.
        # Initialised to {} so the read never races an unset attribute. Never persisted.
        self._last_skill_match_scores: Dict[str, float] = {}

        # Safety-net rescan trigger (plan §6.2): worker compares this each idle tick.
        self._last_config_version = -1

        self._worker: Optional[threading.Thread] = None
        self._started = False
        self._start_lock = threading.Lock()

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the daemon worker.

        Idempotent while the worker is alive, but able to RESPAWN a dead one. The
        original implementation guarded purely on ``self._started`` — once set, a later
        ``start()`` was a no-op even after the thread had died (e.g. a pool stop→resume
        cycle calls :meth:`stop` and never brings the worker back). Now we also check
        liveness: if the flag is set but the thread object is gone or not alive, reset
        state and spawn a fresh thread. This makes ``start()`` safe to call repeatedly —
        idempotent when alive, reviving when dead. Guarded by ``_start_lock`` so the
        liveness check + respawn are atomic under concurrent calls (plan §2.1/§2.3).
        """
        with self._start_lock:
            if self._started and self._worker is not None and self._worker.is_alive():
                return  # already running — idempotent no-op
            # Dead (or never started): reset state and respawn a fresh worker.
            self._started = True
            self._worker = threading.Thread(target=self._run, name='memory-hint-worker', daemon=True)
            self._worker.start()

    def stop(self) -> None:
        """Best-effort stop (daemon threads die with the process anyway)."""
        # Put a sentinel; the worker exits. Not joined — main loop never blocks.
        try:
            self._job_queue.put_nowait(None)
        except Exception:  # noqa: BLE001
            pass
        # Reset the lifecycle flag so a later start() is NOT blocked by the stale
        # ``_started`` flag (see :meth:`start` liveness check). The thread object is left
        # as-is — start()'s ``is_alive()`` check decides whether to respawn.
        with self._start_lock:
            self._started = False

    # ── Producer (turn-loop hook) ────────────────────────────────────────────

    def submit(self, instance_name: str, query: str, agent_class: str, turn: int = -1,
               skill_query: 'Optional[str]' = None) -> 'Optional[HintHandle]':
        """Non-blocking submit of a hint job. Most-recent-wins per instance.

        A newer submit REPLACES any still-pending job for the same instance: the pending
        dict is updated in place and its generation counter bumped. The transport queue
        may therefore hold stale duplicates (queue.Queue can't remove arbitrary items);
        the worker filters them by comparing each popped job's generation against the
        current one, so only the most recent submission for an instance is ever processed.

        BUG_0382 (same-turn delivery): when ``settings.MEMORY_HINT_INLINE`` is True, the
        job carries a fresh ``HintHandle`` and this method RETURNS it (the caller stashes
        it on the instance for the post-Phase-4 peek). When inline is OFF it returns
        ``None`` and attaches no extra key to the job — the path is byte-identical to today.
        """
        if not (instance_name and query and query.strip()):
            return None
        now = time.monotonic()
        with self._pending_lock:
            gen = self._generation.get(instance_name, 0) + 1
            self._generation[instance_name] = gen
            # Skill sub-pipeline uses its own (shorter) query; fall back
            # to the memory query for legacy callers that pass only one.
            job = {
                'instance_name': instance_name,
                'query': query,
                'skill_query': skill_query if skill_query and skill_query.strip() else query,
                'agent_class': agent_class,
                'submitted_at': now,
                'turn': turn,
                '_gen': gen,
            }
            handle = None
            if settings.MEMORY_HINT_INLINE:
                # Same-turn mode: hand the caller a non-blocking completion handle. The
                # worker marks it ready once hint_text is final; the engine peek claims
                # inline (SYSTEM note) or abandons (defers to turn B). See plan §3/§3.1.
                handle = HintHandle(instance_name, gen)
                job['handle'] = handle
            # Replace any existing pending job for this instance (most-recent-wins).
            self._pending[instance_name] = job
        try:
            self._job_queue.put_nowait(job)
            if settings.DEBUG_SLOTS:
                logger.debug('[MEMORY_HINT] %s: hint job submitted (turn=%d, query_len=%d, skill_query_len=%d)',
                             instance_name, turn, len(query), len(job['skill_query']))
        except Exception as e:  # noqa: BLE001 — never block/raise on the main path
            logger.debug('[MEMORY_HINT] submit failed for %s: %s', instance_name, e)
        return handle

    def forget_instance(self, instance_name: str) -> None:
        """Drop any pending hint job for a dismissed/terminated instance (BUG_0382 §5).

        Cancels a never-processed or mid-flight job so it cannot linger in the pending
        set, and marks its handle (if any) 'deferred'+abandoned so a worker that finishes
        RIGHT after dismissal does not queue a tool-warning for a dead instance — defense
        in depth alongside the worker's own get_instance→None drop. Best-effort; the call
        sites guard it. No hang risk: nothing here blocks.
        """
        try:
            with self._pending_lock:
                job = self._pending.pop(instance_name, None)
                self._generation.pop(instance_name, None)
            h = (job or {}).get('handle') if job else None
            if h is not None:
                with h.lock:
                    if h.owner is None:  # don't overwrite a peek that already claimed inline
                        h.abandoned = True
                        h.owner = 'deferred'
        except Exception as e:  # noqa: BLE001 — best-effort, never break dismissal/terminate
            logger.debug('[MEMORY_HINT] forget_instance failed for %s: %s', instance_name, e)

    # ── Vault index management ───────────────────────────────────────────────

    def rescan_vaults(self) -> None:
        """(Re)discover vaults and rebuild the merged matcher index (background-safe).

        ALL reads/writes of ``self._vault_indexes`` happen inside ONE
        ``with self._index_lock:`` block. A concurrent ``_display_path`` / match
        iterates that dict under the same lock, so mutating it outside would risk a
        RuntimeError (dict changed size during iteration) or a torn read. The lock is
        an RLock, so nesting is fine. We hold it across the per-vault ``rescan()``
        calls on purpose: rescans are infrequent and small, and keeping everything in
        one critical section guarantees the merged index + matcher see one consistent
        dict (no half-built state ever visible to a reader).
        """
        try:
            om = getattr(self._pool, 'operation_manager', None)
            vault_roots = discover_vaults(om)
            with self._index_lock:
                new_indexes: Dict[Path, VaultIndex] = {}
                changed = False
                for root in vault_roots:
                    idx = self._vault_indexes.get(root)
                    if idx is None:
                        idx = VaultIndex(root)
                        self._vault_indexes[root] = idx
                        # A brand-new index has no documents yet — build it now.
                        changed = idx.rescan() or True
                    else:
                        changed = idx.rescan() or changed
                    new_indexes[root] = idx

                # Drop indexes for vaults that no longer exist.
                for root in list(self._vault_indexes.keys()):
                    if root not in new_indexes:
                        del self._vault_indexes[root]
                        changed = True

                # Key by BARE vault-relative path (plan §3.1/§3.4): the dedup set, cooldown
                # map and stats sidecar all use bare rel_path, so the matcher must too —
                # otherwise a read recorded as "x.md" never matches the hinted key
                # "proj/x.md". Cross-vault filename collisions are rare and acceptable here
                # (first vault wins); correctness of dedup is the priority.
                merged = {}
                hubs = {}
                vault_of = {}
                for root, idx in self._vault_indexes.items():
                    for rel, doc in idx.documents.items():
                        # First vault wins on collision; keep that same vault's hub slug
                        # and recorded root.
                        if rel in merged:
                            continue
                        merged[rel] = doc
                        vault_of[rel] = root
                        # 4th tuple element is the leaf's hub slug (Feature B), None if absent.
                        if len(doc) > 3 and doc[3]:
                            hubs[rel] = doc[3]
                self._matcher.set_documents(merged)
                # Rebind the hub map and the vault-root map atomically under the same lock
                # the matcher is set under, so breadcrumbs and absolute hint paths render
                # for exactly the indexed doc set.
                self._hubs = hubs
                self._vault_of = vault_of
            # Rescan completion is a meaningful state change (index rebuilt) — INFO.
            logger.info('[MEMORY_HINT] rescan_vaults: %d vault(s), %d lesson(s), changed=%s',
                        len(self._vault_indexes), len(merged), changed)
            # Invalidate the in-memory lesson ledger mirror (BUG_0317) so the next weight>0
            # bandit turn rebuilds it from the (possibly changed) per-vault sidecars. Plain
            # atomic bool store — no lock needed; a benign missed set self-heals next turn.
            self._memory_stats_ready = False
        except Exception as e:  # noqa: BLE001 — best-effort, never raise
            logger.debug('[MEMORY_HINT] rescan_vaults failed: %s', e)

    def rescan_vaults_background(self) -> None:
        """Kick off the initial vault rescan on a daemon thread (BUG_0310 R2).

        Boot used to call ``rescan_vaults()`` SYNCHRONOUSLY, walking every
        ``.agent_lessons`` vault and rebuilding the matcher index on the BOOT thread
        — a cost that grows with the lesson corpus. The hint index is best-effort and
        non-critical, so the initial build is deferred here off the critical path.

        The ONLY observable change: the first hint issued right after boot may briefly
        see an EMPTY index until this background rescan finishes. That is acceptable and
        bounded because:
          (a) every index mutation already happens under ``self._index_lock`` (see
              :meth:`rescan_vaults`), so a concurrent reader never sees a half-built or
              torn index — it just sees the (still empty) dict from before the rescan; and
          (b) the worker's idle tick calls ``_maybe_rescan_if_config_changed()``, whose
              FIRST tick always rescans: the manager's ``_last_config_version`` starts at
              -1 while the pool's ``_config_version`` starts at 0, so ``0 != -1`` fires a
              rescan even with zero config events. The empty index therefore never
              persists indefinitely, independent of this one-shot thread.

        Safe to call from any thread: ``rescan_vaults()`` serializes all state under the
        RLock, so this daemon thread coexists with the hint worker and the config-version
        safety net with no race. ``daemon=True`` so a slow/hung vault walk can never block
        interpreter exit.
        """
        threading.Thread(
            target=self.rescan_vaults,
            name='memory-hint-initial-rescan',
            daemon=True,
        ).start()

    def _maybe_rescan_if_config_changed(self) -> None:
        """Safety net: rescan if pool._config_version advanced (plan §6.2)."""
        try:
            version = getattr(self._pool, '_config_version', -1)
            if version != self._last_config_version:
                self._last_config_version = version
                self.rescan_vaults()
        except Exception as e:  # noqa: BLE001
            logger.debug('[MEMORY_HINT] config-version poll failed: %s', e)

    # ── Settings (read live each cycle) ──────────────────────────────────────

    def _settings(self) -> dict:
        cfg = getattr(self._pool, 'llm_cfg', None) or {}
        # All numeric reads are live UI settings; each falls back to its module
        # default when absent OR invalid (defensive — a bad persisted value must
        # never crash the worker).
        try:
            cooldown = float(cfg.get('memory_hint_cooldown_seconds', HINT_COOLDOWN_SECONDS))
        except (TypeError, ValueError):
            cooldown = HINT_COOLDOWN_SECONDS
        # ``memory_hint_threshold`` is now an optional OVERRIDE / kill-switch:
        # the primary gate is the adaptive floor (EWMA of per-turn top-1 scores).
        # A value > 0 is used as a MINIMUM floor (max(floor, threshold)) — it can
        # only make hints rarer, never more frequent. 0 (or absent) = pure
        # adaptive behavior. See the module docstring for the gate design.
        try:
            threshold = float(cfg.get('memory_hint_threshold', 0.0))
        except (TypeError, ValueError):
            threshold = 0.0
        try:
            max_entries = int(cfg.get('memory_hint_max_entries', 3))
        except (TypeError, ValueError):
            max_entries = 3
        try:
            query_chars = int(cfg.get('memory_hint_query_chars', 2000))
        except (TypeError, ValueError):
            query_chars = 2000
        # Skill sub-pipeline cap, separate from the memory cap.
        try:
            skill_query_chars = int(cfg.get('memory_hint_skill_query_chars', 1000))
        except (TypeError, ValueError):
            skill_query_chars = 1000
        # Master sub-toggle for skill suggestions within memory hints (plan §D7):
        # ON by default; a user who finds skill spam can silence just the skill part
        # without disabling memory hints entirely.
        skill_suggestions = bool(cfg.get('memory_hint_skill_suggestions', True))
        # ``memory_hint_skill_threshold``: raise-only OVERRIDE floor for the SKILL
        # sub-pipeline. Deliberately SEPARATE from ``memory_hint_threshold`` (memory
        # cosine scale) — reusing one setting across two score measures is precisely
        # the bug class BUG_0041 is about. 0 / absent = pure adaptive.
        try:
            skill_threshold = float(cfg.get('memory_hint_skill_threshold', 0.0))
        except (TypeError, ValueError):
            skill_threshold = 0.0
        # BUG_0263: ``skill_autoload_enabled`` is the master toggle for auto-loading a skill
        # that has been hinted repeatedly; ON by default. ``skill_autoload_threshold`` is the
        # per-session hint count at which a not-yet-loaded hinted skill is injected as a real
        # skill load (default 3, tunable down to 2). Int-tolerant — a bad persisted value falls
        # back to the default instead of crashing the hint path.
        skill_autoload_enabled = bool(cfg.get('memory_hint_skill_autoload_enabled', True))
        try:
            skill_autoload_threshold = int(cfg.get('memory_hint_skill_autoload_threshold', 3))
        except (TypeError, ValueError):
            skill_autoload_threshold = 3
        # BUG_0469: ``skill_relevance_gate`` is the OFF-by-default toggle that replaces the
        # fixed count-threshold auto-load with a per-turn relevance/recency gate; ``
        # skill_relevance_band`` is the [0,1] relevance-score threshold the ON path uses.
        # Both are llm_cfg-sourced (sibling of the autoload_* keys above) and MUST be mapped
        # to unprefixed names here — _settings() maps every key explicitly, one line per key,
        # with NO automatic prefix strip, so omitting them makes the consumer's
        # settings.get('skill_relevance_gate', False) return the default forever (inert toggle).
        skill_relevance_gate = bool(cfg.get('memory_hint_skill_relevance_gate', False))
        try:
            skill_relevance_band = max(0.0, min(1.0, float(cfg.get('memory_hint_skill_relevance_band', 0.5))))
        except (TypeError, ValueError):
            skill_relevance_band = 0.5
        return {
            'enabled': bool(cfg.get('memory_hint_enabled', False)),
            'threshold': threshold,
            'max_entries': max_entries,
            'cooldown_seconds': cooldown,
            'query_chars': query_chars,
            'skill_query_chars': skill_query_chars,
            'skill_suggestions': skill_suggestions,
            'skill_threshold': skill_threshold,
            'skill_autoload_enabled': skill_autoload_enabled,
            'skill_autoload_threshold': skill_autoload_threshold,
            'skill_relevance_gate': skill_relevance_gate,
            'skill_relevance_band': skill_relevance_band,
            # BUG_0382: same-turn delivery is active iff the module-level sub-toggle AND
            # the master memory_hint_enabled gate are both on. _process_job reads this to
            # decide whether to mark the job's handle ready (the handle only exists when
            # inline was on at submit time, so this re-check just keeps the worker in sync
            # with a UI toggle that flipped mid-flight).
            'inline': bool(settings.MEMORY_HINT_INLINE and cfg.get('memory_hint_enabled', False)),
        }

    def _current_floor(self, override: float) -> float:
        """Effective signal floor for this turn.

        The adaptive EWMA floor, optionally raised by the user's
        ``memory_hint_threshold`` override — which can only make the gate stricter,
        never looser. The ``FLOOR_MIN`` bound is applied HERE, in exactly one place
        (the read path): ``_update_floor`` may store an unbounded EWMA value, and
        the seed is always ≥ FLOOR_MIN, so this single clamp covers every case.
        """
        with self._floor_lock:
            floor = max(FLOOR_MIN, self._adaptive_floor)
        if override > 0.0:
            floor = max(floor, override)
        return floor

    def _update_floor(self, top1: float) -> None:
        """Feed one processed turn's top-1 score into the EWMA floor (unbounded).

        Called on EVERY job that produced matches (fire or skip), so the floor
        tracks the corpus's own score distribution regardless of gate outcome.
        No ``FLOOR_MIN`` clamp here — :meth:`_current_floor` applies the bound at
        read time, in exactly one place. In-memory only — no persistence by design.
        """
        with self._floor_lock:
            self._adaptive_floor = EWMA_ALPHA * top1 + (1.0 - EWMA_ALPHA) * self._adaptive_floor

    def _current_skill_floor(self, override: float) -> float:
        """Effective SKILL signal floor for this turn (BUG_0041).

        The adaptive EWMA floor, optionally raised by ``memory_hint_skill_threshold``.
        Raise-only, same contract as :meth:`_current_floor`. ``SKILL_FLOOR_MIN`` is
        applied HERE, in exactly one place (the read path); the seed is already
        >= SKILL_FLOOR_MIN so this single clamp covers every case. Completely
        independent of the memory cosine floor (different measure, different lock).
        """
        with self._skill_floor_lock:
            floor = max(SKILL_FLOOR_MIN, self._skill_adaptive_floor)
        if override > 0.0:
            # Clamp to 1.0 (the scorer's own ceiling) and NOT to
            # SKILL_HINT_MIN_SCORE: capping at 0.15 — the very value that never fires
            # on real queries — would make the only user-facing "too many hints" knob
            # unable to reach the range where it matters. 1.0 also keeps this gate
            # decoupled from the env-configurable SKILL_MATCH_THRESHOLD. Mirrors
            # _handle_memory_hint_threshold (config_handlers.py:700).
            floor = max(floor, min(override, 1.0))
        return floor

    def _update_skill_floor(self, top1: float, n_in_vocab: int) -> None:
        """Feed one processed turn's top-1 SKILL score into the skill EWMA (unbounded).

        Called on EVERY job that produced skill matches (fire or skip) so the floor
        tracks the corpus's own score distribution regardless of gate outcome. Jobs
        with NO matches never reach this method, so they cannot pull the floor down
        (the memory pipeline's equivalent contract, mirrored).

        The score is LENGTH-CORRECTED before averaging (review finding 2). Raw ``top1``
        is bimodal — ~0.32 at small in-vocab mass, ~0.07 at large — and an EWMA of a
        bimodal stream converges to a weighted MEAN, which re-suppresses one class
        permanently. Correcting for the mass dependence first makes the EWMA track a
        comparable signal:

            norm = top1 * (n_in_vocab / max(n_in_vocab, SKILL_REF_TOKENS))

        The factor ``n / max(n, REF)`` is ALWAYS ``<= 1``, so this **DEFLATES** rather
        than boosts: short queries (high scores caused by a tiny in-vocab denominator)
        are pulled DOWN toward the long-query scale; at or above ``REF`` the feed passes
        through at its true value. Example: ``top1=0.32, n_in_vocab=6, REF=40`` →
        ``norm = 0.048``, not 0.32. The long class passes through UNCHANGED — the
        correction moves the converged floor only ~3% (0.0717 → 0.0698 at a
        15%/85% short/long mix), and that is still above the measured 0.066 long-query
        top, so convergence can stop the long class from firing. KNOWN-OPEN ITEM:
        if post-deployment monitoring confirms the long class is suppressed,
        ``SKILL_FLOOR_MIN`` must come down below 0.066 (the measured long-query top).

        ``n_in_vocab <= 0`` means "stats unavailable" (the fallback path in
        :meth:`_match_skills_for_hint`), NOT "zero in-vocab tokens" — zero is a
        legitimate value inside this formula, so an explicit branch treats unknown as
        pass-through rather than computing ``norm = top1 * (0/REF) = 0.0``, which would
        drive the floor to its hard bound in ~20 turns and silently disable calibration.

        No ``SKILL_FLOOR_MIN`` clamp here — :meth:`_current_skill_floor` bounds it at
        read time, in exactly one place. In-memory only, no persistence by design.
        """
        if n_in_vocab > 0:
            norm = top1 * (n_in_vocab / max(n_in_vocab, SKILL_REF_TOKENS))
        else:
            norm = top1          # stats unavailable (fallback path) → no correction
        with self._skill_floor_lock:
            self._skill_adaptive_floor = (
                SKILL_EWMA_ALPHA * norm + (1.0 - SKILL_EWMA_ALPHA) * self._skill_adaptive_floor
            )

    # ── Self-adapting skill-hint bandit (Thompson Sampling) ──────────────────
    # Value ranking that replaces Gate-4's demote re-rank when SKILL_BANDIT_WEIGHT > 0.
    # All state is in-memory only (like the floor above); all entry points are best-effort
    # — any failure degrades to the raw score order, never blanks a hint, never raises into
    # _process_job. The bandit is O(1)/skill over the ≤10 post-gate candidates; the only
    # corpus-wide read (p̄) is derived once and cached, never re-scanned per turn (plan §9.2).

    def _bandit_pbar(self, metrics: dict) -> float:
        """Running global action-rate ``p̄ = Σ min(loads, hints) / Σ hints`` over the ledger.

        Excludes the synthetic ``self-augmentation`` key (≈708 init-AUTO loads against ~4
        hints would otherwise inflate the base rate) and skills with ``hints <= 0``. A cached
        NON-ZERO base-rate is authoritative and returned verbatim — a single ledger scan, O(1)
        on every later turn, which is what keeps per-turn bandit cost independent of corpus
        size (plan §9.2). A 0.0 result (empty/cold/corrupt ledger) is NOT cached: the ledger
        may simply not be loaded on the very first bandit-on turn, so we re-derive until a real
        base-rate appears (plan §5.4) rather than permanently neutralising value ranking.
        Scanning an empty ledger is trivial, so steady state stays O(1)/skill. Callers treat
        ``p̄ ≤ ε`` as "no value signal" (neutral multiplier 1.0), so a cold corpus neither
        crashes nor collapses.
        """
        with self._skill_bandit_lock:
            cached = self._skill_bandit_pbar
        if cached is not None and cached > 0.0:   # real base-rate → authoritative, no re-scan
            return cached
        num = den = 0
        try:
            for nm, entry in metrics.items():
                if nm == 'self-augmentation' or not isinstance(entry, dict):
                    continue
                hints = int(entry.get('hints', 0) or 0)
                if hints <= 0:
                    continue
                loads = int(entry.get('agent_selected_loads', 0) or 0)   # BUG_0356: deliberate loads
                num += loads if loads < hints else hints   # clip to trials, same as posterior
                den += hints
        except Exception as e:  # noqa: BLE001 — best-effort: unreadable ledger → neutral
            logger.debug('[MEMORY_HINT] bandit p̄ derive failed: %s', e)
            den = 0
        pbar = (num / den) if den > 0 else 0.0
        if pbar > 0.0:                             # lock in only a real base-rate; 0.0 re-derives
            with self._skill_bandit_lock:
                self._skill_bandit_pbar = pbar
        return pbar

    def _sample_beta(self, a: float, b: float) -> float:
        """One ``Beta(a, b)`` draw via two ``Gamma(·, 1)`` samples. A degenerate side (a≤0 or
        b≤0) returns the posterior mean so the sampler NEVER raises — the value signal is
        best-effort; under the clip the posterior is well-formed (a, b ≥ 0), degenerate only
        in the ``p̄ = 1.0`` edge. The two draws run under the bandit lock so the shared RNG
        stays atomic when a harness drives the worker from multiple threads (CPython's
        ``random.Random`` is not thread-safe). The MEMORY bandit has no independent sampler —
        its ``_value_rank`` draws route through this SAME method, so they serialize under this
        shared ``_skill_bandit_lock``/``_skill_bandit_rng`` too; ``_memory_bandit_lock`` guards
        the memory bandit's own state (ledger mirror / p̄ / fire-rate bar), NOT sampling."""
        if a <= 0.0 or b <= 0.0:
            tot = a + b
            return (a / tot) if tot > 0.0 else 0.0
        with self._skill_bandit_lock:
            x = self._skill_bandit_rng.gammavariate(a, 1.0)
            y = self._skill_bandit_rng.gammavariate(b, 1.0)
        tot = x + y
        return (x / tot) if tot > 0.0 else (a / (a + b))

    def _get_skill_bandit_bar(self) -> float:
        """Thread-safe read of the admission bar θ_min (in-memory controller state)."""
        with self._skill_bandit_lock:
            return self._skill_bandit_bar

    def _update_skill_fire_rate(self, fired: bool) -> None:
        """Feed one processed skill-hint turn's fired-indicator to the fire-rate controller.

        Drifts the admission bar θ_min toward holding ``SKILL_BANDIT_TARGET_FIRE`` (plan §6.3):
        over-firing (fire EWMA > target) raises the bar (suppress more); under-firing lowers it
        (admit more). θ_min is bounded to ``[0, θ_max]`` (θ_max < 1) so mass-suppression is
        structurally impossible; θ_min = 0 (the seed) = admit-all = rank-only identity. Mirrors
        the EWMA floor: in-memory only, re-seeds per process, never persisted. Best-effort.
        """
        try:
            with self._skill_bandit_lock:
                alpha = SKILL_EWMA_ALPHA        # reuse the floor's per-turn damping constant
                self._skill_fire_p = (alpha * (1.0 if fired else 0.0)
                                      + (1.0 - alpha) * self._skill_fire_p)
                new_bar = (self._skill_bandit_bar
                           + SKILL_BANDIT_GAIN * (self._skill_fire_p - SKILL_BANDIT_TARGET_FIRE))
                self._skill_bandit_bar = max(0.0, min(SKILL_BANDIT_THETA_MAX, new_bar))
        except Exception as e:  # noqa: BLE001 — best-effort, never break the hint path
            logger.debug('[MEMORY_HINT] bandit fire-rate update failed: %s', e)

    def _value_rank(self, candidates, scores, ledger_getter, pbar, theta_min,
                    w, m_floor, m0, neutral_keys=frozenset()):
        """Shared base-rate-centred Thompson-Sampling value re-rank (BUG_0316/0317).

        Extracted VERBATIM from the skill Gate-4 bandit so the skill and memory pipelines
        share one implementation; behaviour is unchanged for skills. For each candidate:
        posterior ``Beta(m0*pbar + s, m0*(1-pbar) + f)`` with ``s = min(loads_or_reads,
        hints)`` (the ledger getter supplies both); draw θ once; admit only ``θ >= theta_min``
        (theta_min=0 ⇒ admit-all); effective = ``relevance * (1 + w*(clamp(θ/pbar, m_floor,
        1/m_floor) - 1))``; sort descending.

        Never raises / never blanks: ``ledger_getter`` may raise (TypeError/ValueError →
        prior (0,0)); ``_sample_beta`` failure → posterior mean; ``pbar <= 1e-9`` (cold/empty
        ledger) ⇒ neutral raw order; if EVERY candidate falls below the bar the raw order is
        kept (admitted-empty guard). ``neutral_keys`` (e.g. skill ``self-augmentation``) are
        returned with their raw relevance, never value-ranked. Returns the reordered list
        (same elements), or ``list(candidates)`` unchanged when nothing admits.
        """
        m_max = 1.0 / m_floor if m_floor > 0.0 else 1.0

        def _eff(nm):
            if nm in neutral_keys:                     # synthetic key: never value-ranked
                return scores.get(nm, 0.0)
            rel = scores.get(nm, 0.0)
            if pbar <= 1e-9:                           # cold start / empty ledger → no value signal
                return rel
            try:
                loads, hints = ledger_getter(nm)
            except (TypeError, ValueError):            # malformed ledger row → prior (0, 0)
                loads = hints = 0
            a, b = _bandit_posterior(loads, hints, pbar, m0)
            try:
                theta = self._sample_beta(a, b)
            except Exception:                          # sampler failure → posterior mean (no raise)
                theta = (a / (a + b)) if (a + b) > 0.0 else pbar
            if theta_min > 0.0 and theta < theta_min:  # bounded bar (θ_min=0 ⇒ admit-all)
                return None
            mult = theta / pbar
            if mult < m_floor:
                mult = m_floor
            elif mult > m_max:
                mult = m_max
            return rel * (1.0 + w * (mult - 1.0))      # blend: W=0 raw, W=1 ⇒ full TS re-rank

        admitted = []
        for nm in candidates:
            eff = _eff(nm)
            if eff is None:                            # below admission bar → skip candidate
                continue
            admitted.append((nm, eff))
        if not admitted:                               # all filtered ⇒ keep raw order (never blank)
            return list(candidates)
        admitted.sort(key=lambda t: t[1], reverse=True)
        return [nm for nm, _eff in admitted]

    def _memory_pbar(self) -> float:
        """Running global action-rate ``p̄ = Σ min(reads, hints) / Σ hints`` over the merged
        lesson ledger mirror (memory analogue of :meth:`_bandit_pbar`).

        A cached NON-ZERO base-rate is authoritative and returned verbatim — scanning the
        (seeded) in-memory mirror keeps per-turn bandit cost independent of corpus size. A
        0.0 result (cold/empty ledger) is NOT cached so value ranking is never permanently
        neutralised. Scans ``self._memory_stats`` (seeded by _refresh_memory_stats), not disk.
        """
        with self._memory_bandit_lock:
            cached = self._memory_bandit_pbar
        if cached is not None and cached > 0.0:        # real base-rate → authoritative, no re-scan
            return cached
        num = den = 0
        try:
            with self._memory_bandit_lock:
                stats = dict(self._memory_stats)       # snapshot; arithmetic runs unlocked
            for entry in stats.values():
                if not isinstance(entry, dict):        # corrupt/mock ROW → skip (neutral)
                    continue
                hints = int(entry.get('hints', 0) or 0)
                if hints <= 0:
                    continue
                reads = int(entry.get('reads', 0) or 0)
                num += reads if reads < hints else hints   # clip to trials, same as posterior
                den += hints
        except Exception as e:  # noqa: BLE001 — best-effort: unreadable ledger → neutral
            logger.debug('[MEMORY_HINT] memory p̄ derive failed: %s', e)
            den = 0
        pbar = (num / den) if den > 0 else 0.0
        if pbar > 0.0:                                 # lock in only a real base-rate; 0.0 re-derives
            with self._memory_bandit_lock:
                self._memory_bandit_pbar = pbar
        return pbar

    def _refresh_memory_stats(self) -> None:
        """(Re)build the in-memory merged lesson ledger mirror from the per-vault
        ``memory_stats.json`` sidecars — the memory analogue of loading metrics once.

        Seeded-once: a no-op once ``_memory_stats_ready`` (steady-state zero disk reads per
        turn — the ON-mode perf invariant). ``rescan_vaults`` clears the flag so the mirror
        rebuilds on the next weight>0 turn. First-vault-wins on a rel_path collision (mirrors
        _display_path). Each vault sidecar is read through ``load_stats`` (which migrates
        legacy bare-int values). Best-effort.
        """
        if self._memory_stats_ready:
            return
        merged = {}
        try:
            with self._index_lock:
                roots = list(self._vault_indexes.keys())
            from .stats import load_stats
            for root in roots:
                for rel, entry in load_stats(root).items():
                    if rel in merged:                  # first vault wins on collision
                        continue
                    merged[rel] = {'reads': int(entry.get('reads', 0) or 0),
                                   'hints': int(entry.get('hints', 0) or 0)}
        except Exception as e:  # noqa: BLE001 — best-effort: cold/empty ledger is fine
            logger.debug('[MEMORY_HINT] memory stats refresh failed: %s', e)
        with self._memory_bandit_lock:
            self._memory_stats = merged
            self._memory_bandit_pbar = None            # force p̄ re-derive against the new mirror
            self._memory_stats_ready = True

    def _bump_memory_mirror_reads(self, rel: str) -> None:
        """Mirror a lesson read count into the in-memory ledger so p̄ / the posterior see it
        between turns without a disk re-scan. Best-effort; no-op before the mirror is seeded."""
        if not self._memory_stats_ready:
            return
        with self._memory_bandit_lock:
            entry = self._memory_stats.setdefault(rel, {'reads': 0, 'hints': 0})
            entry['reads'] = int(entry.get('reads', 0) or 0) + 1

    def _bump_memory_mirror_hints(self, rel: str) -> None:
        """Mirror a lesson hint-render count into the in-memory ledger (the bandit reward
        numerator's per-turn increment). Best-effort; no-op before the mirror is seeded."""
        if not self._memory_stats_ready:
            return
        with self._memory_bandit_lock:
            entry = self._memory_stats.setdefault(rel, {'reads': 0, 'hints': 0})
            entry['hints'] = int(entry.get('hints', 0) or 0) + 1

    def _get_memory_bandit_bar(self) -> float:
        """Thread-safe read of the memory admission bar θ_min (in-memory controller state)."""
        with self._memory_bandit_lock:
            return self._memory_bandit_bar

    def _update_memory_fire_rate(self, fired: bool) -> None:
        """Feed one processed memory-hint turn's fired-indicator to the fire-rate controller.

        Drifts θ_min toward holding ``MEMORY_BANDIT_TARGET_FIRE``: over-firing raises the bar
        (suppress more); under-firing lowers it. θ_min bounded to ``[0, MEMORY_BANDIT_THETA_MAX]``
        (θ_max < 1) so mass-suppression is structurally impossible; θ_min = 0 (the seed) =
        admit-all = rank-only identity. In-memory only, re-seeds per process, never persisted.
        Best-effort. Mirrors _update_skill_fire_rate; reuses the memory floor's EWMA damping
        constant ``EWMA_ALPHA`` for the fire EWMA.
        """
        try:
            with self._memory_bandit_lock:
                alpha = EWMA_ALPHA                     # reuse the floor's per-turn damping constant
                self._memory_fire_p = (alpha * (1.0 if fired else 0.0)
                                       + (1.0 - alpha) * self._memory_fire_p)
                new_bar = (self._memory_bandit_bar
                           + MEMORY_BANDIT_GAIN * (self._memory_fire_p - MEMORY_BANDIT_TARGET_FIRE))
                self._memory_bandit_bar = max(0.0, min(MEMORY_BANDIT_THETA_MAX, new_bar))
        except Exception as e:  # noqa: BLE001 — best-effort, never break the hint path
            logger.debug('[MEMORY_HINT] memory bandit fire-rate update failed: %s', e)

    def _vault_root_for(self, rel_posix: str, roots: Optional[List[Path]] = None) -> Optional[Path]:
        """Resolve a POSIX vault-relative lesson path to the vault ROOT that holds it.

        Order: the recorded rel → root map (filled at index-build time, so the root
        stays correct even if the file has since moved or been deleted) → last-resort
        ``is_file()`` walk over the candidate roots (first hit wins) → ``None``.
        ``roots`` is an ordered snapshot captured under ``_index_lock`` at match time;
        when omitted, the live ``_vault_indexes`` keys are snapshotted here.
        """
        root = self._vault_of.get(rel_posix)
        if root is not None:
            return root
        if roots is not None:
            candidates = list(roots)
        else:
            with self._index_lock:
                candidates = list(self._vault_indexes.keys())
        for cand_root in candidates:
            if (cand_root / rel_posix).is_file():
                return cand_root
        return None

    def _resolve_vault_root(self, rel: str, roots: Optional[List[Path]] = None):
        """Resolve a vault-relative lesson path to the vault ROOT that holds it.

        Consults the recorded rel → root map first, then falls back to the
        first-hit-wins ``is_file()`` walk over the candidate vault roots. Returns
        ``None`` when no vault holds it (or none exist), which callers treat as "skip
        the durable per-vault write". Best-effort, never raises. Routes the weight-gated
        ``hints`` ledger bump to the correct vault sidecar.
        """
        rel = str(rel)
        normalized = rel.replace('\\', '/')
        try:
            return self._vault_root_for(normalized, roots)
        except Exception as e:  # noqa: BLE001 — best-effort, never raise
            logger.debug('[MEMORY_HINT] _resolve_vault_root failed for %s: %s', rel, e)
        return None

    # ── Worker loop ──────────────────────────────────────────────────────────

    def _run(self) -> None:
        logger.debug('[MEMORY_HINT] worker started')
        while True:
            try:
                job = self._job_queue.get(timeout=0.5)
            except queue.Empty:
                # Idle tick: cheap config-version safety-net rescan.
                self._maybe_rescan_if_config_changed()
                continue
            if job is None:  # sentinel → stop
                break
            name = job.get('instance_name')
            # Stale-duplicate filter (most-recent-wins): a newer submit() may have bumped
            # this instance's generation and replaced the pending entry. If the popped
            # job's generation no longer matches, it was superseded — drop it WITHOUT
            # clearing the current (newer) pending entry.
            with self._pending_lock:
                if name is not None and job.get('_gen') != self._generation.get(name):
                    # BUG_0416: most-recent-wins drop is INTENDED (don't deliver a stale
                    # hint), so we do NOT change the behavior — only count it so this loss
                    # path becomes observable (it never reaches _deliver or any other counter).
                    self._hint_stale_dropped += 1
                    continue
            try:
                self._process_job(job)
            except Exception as e:  # noqa: BLE001 — never let the worker die
                logger.debug('[MEMORY_HINT] process_job failed for %s: %s', name, e)
            finally:
                with self._pending_lock:
                    if name is not None and job.get('_gen') == self._generation.get(name):
                        # Only clear the pending entry + generation if this was still the
                        # current job (a concurrent submit may have replaced it meanwhile).
                        self._pending.pop(name, None)
                        self._generation.pop(name, None)

    def _finalize_inline_handle(self, job: dict, inst, name: str, hint_text: str) -> None:
        """Resolve one hint job's delivery mode: claim-inline vs queue-deferred.

        BUG_0382 §3/§3.1. When the job carries a completion handle (inline mode), the
        worker sets ``ready`` + makes the defer-decision in ONE ``h.lock`` region, so it
        is mutually exclusive with the engine peek's whole claim/abandon decision:

        - If the peek already ran-and-abandoned this job (inline lost), own it as
          'deferred' and queue it onto the tool-warning path (turn B) — the existing
          behavior.
        - If the peek has not run yet, leave the job unowned; the peek will claim inline
          (or re-abandon under the SAME lock) — exactly one outcome is guaranteed.

        When there is no handle (inline OFF, or the handle was already claimed), fall back
        to the legacy _deliver path. ``_deliver`` runs OUTSIDE ``h.lock`` so the worker
        lock is never coupled to ``inst._compression_lock`` (plan §8.3).
        """
        h = job.get('handle')
        if h is None:
            self._deliver(inst, name, hint_text, mode='deferred')
            return
        need_queue = False
        with h.lock:
            h.text = hint_text
            h.ready.set()
            # Only queue the legacy tool-warning if the peek already ran-and-abandoned this
            # job. If the peek has not run, leave it unowned — it will claim inline.
            if h.owner is None and h.abandoned:
                h.owner = 'deferred'
                need_queue = True
        if need_queue:
            self._deliver(inst, name, hint_text, mode='deferred')

    def _process_job(self, job: dict) -> None:
        name = job['instance_name']
        query = job['query']

        # TTL drop: don't hint a turn the agent has long since passed.
        if time.monotonic() - job.get('submitted_at', 0.0) > JOB_TTL_SECONDS:
            logger.debug('[MEMORY_HINT] %s: dropped (job expired, ttl=%.0fs)', name, JOB_TTL_SECONDS)
            return

        settings = self._settings()
        if not settings['enabled']:
            logger.debug('[MEMORY_HINT] %s: skipped (feature disabled)', name)
            return

        # Re-resolve the instance (may be gone/dismissed by delivery time).
        inst = self._pool.get_instance(name)
        if inst is None:
            logger.debug('[MEMORY_HINT] %s: dropped (instance gone)', name)
            return

        # State-change guard: skip sleeping instances (plan §4.3).
        try:
            from agent_cascade.agent_instance import AgentState
            if getattr(inst, 'state', None) == AgentState.SLEEPING:
                logger.debug('[MEMORY_HINT] %s: skipped (SLEEPING)', name)
                return
        except Exception:  # noqa: BLE001
            pass

        # ── Memory sub-pipeline (existing gate; returns bare + display paths) ──
        memory_bare, memory_display = self._match_memories(job, settings, inst)

        # ── Skill sub-pipeline (NEW independent gate; returns skill names) ──
        skill_names = self._match_skills_for_hint(job, settings, inst)
        # Top-1 delivery: _skill_block renders ONLY skill_names[0] (the list is already
        # sorted by Gate-4 effective score). Canonicalize to that single rendered skill
        # before ANY bookkeeping or side effect below — cooldown/counts, ledger bump,
        # telemetry record_hint/hinted_this_session, auto-load gate and conversion ledger
        # must never credit a skill the agent was not shown.
        if len(skill_names) > 1:
            skill_names = skill_names[:1]
        # BUG_0469 Option A: _match_skills_for_hint stashes THIS turn's surviving per-skill
        # relevance scores on self._last_skill_match_scores just before it returns. Read it
        # here (same worker thread → race-free) and thread it to the auto-load gate. The
        # production worker is single-threaded (one _run daemon pops jobs serially), so this
        # transient side-channel is never read by two jobs concurrently. OFF-path never reads
        # it inside _maybe_autoload_skills, so default behavior is byte-identical.
        skill_scores = self._last_skill_match_scores

        # Self-adapting bandit: feed THIS processed skill-hint turn's fired-indicator to the
        # in-memory fire-rate controller, so the admission bar θ_min drifts to hold TARGET_FIRE.
        # Sees the final skill result regardless of which upstream gate caused a skip. Runs ONLY
        # when the bandit is on AND the θ_min controller is on (BUG_0417: SKILL_BANDIT_CONTROLLER
        # defaults OFF ⇒ θ_min stays at its 0.0 seed ⇒ the bandit is rank-only / admit-all). Bandit
        # OFF ⇒ zero extra work, byte-identical to today. Best-effort inside _update_skill_fire_rate
        # — it never raises into the hint path.
        if SKILL_BANDIT_WEIGHT > 0.0 and SKILL_BANDIT_CONTROLLER:
            self._update_skill_fire_rate(bool(skill_names))
        if MEMORY_BANDIT_WEIGHT > 0.0:                    # default-OFF ⇒ zero extra work, inert
            self._update_memory_fire_rate(bool(memory_bare))

        if not memory_bare and not skill_names:
            return

        # Record cooldowns + per-session hint counts BEFORE building the block, so the
        # recurrence marker (BUG_0225) reflects THIS delivery (the Nth hint). Memory and
        # skill state are recorded together in one lock block — never partially updated.
        now = time.monotonic()
        skill_counts: Dict[str, int] = {}
        loaded: set = set()
        with inst._compression_lock:
            for path in memory_bare:
                inst._recently_hinted[path] = now
            if memory_bare:
                inst._last_memory_hint_turn = job.get('turn', -1)
            counts = inst._skill_hint_counts
            for skill_name in skill_names:
                inst._recently_skill_hinted[skill_name] = now
                counts[skill_name] = counts.get(skill_name, 0) + 1
            if skill_names:
                inst._last_skill_hint_turn = job.get('turn', -1)
                # Snapshot counts + loaded-set for rendering (read under the same lock).
                skill_counts = {n: counts.get(n, 0) for n in skill_names}
                loaded = {str(x).lower() for x in (getattr(inst, '_loaded_skill_names', None) or [])}

        # Feature B breadcrumb: resolve each hinted leaf's hub slug (keyed on its bare
        # rel_path) into a list index-aligned with memory_display. memory_bare and
        # memory_display come from the SAME to_hint order in _match_memories, so they
        # align 1:1. Empty hub entries stay empty → byte-identical render (no-op).
        memory_hubs = [self._hubs.get(p) for p in memory_bare] if memory_bare else None
        hint_text = self._build_combined(memory_display, skill_names, skill_counts, loaded,
                                        memory_hubs,
                                        settings.get('skill_autoload_threshold', 3))
        if not hint_text:
            return

        # BUG_0189 #5: credit the skills ACTUALLY rendered, so the Gate-4 precision ledger
        # (the hint-side denominator) tracks what the user saw. Only skill_names — already
        # post-content-gate, post-Gate-4 and post-cap — reach here, so a name dropped or
        # suppressed upstream is never credited. Re-fetch the manager (the `sm` in
        # _match_skills_for_hint is a local there, NOT in this scope), and never let the
        # bump raise: the hint path must not break on a ledger hiccup. Deliberately placed
        # OUTSIDE the inst._compression_lock block above — this path takes _metrics_lock,
        # whose established order is _write_lock -> _metrics_lock (see skills/manager.py),
        # while _compression_lock is engine-owned and must not be held across it.
        if skill_names:
            try:
                _sm = getattr(self._pool, 'skill_manager', None)
                if _sm is not None and hasattr(_sm, 'bump_skill_hints'):
                    _sm.bump_skill_hints(skill_names)
            except Exception as e:  # noqa: BLE001 — best-effort, never break the hint
                logger.debug('[MEMORY_HINT] %s: hint ledger bump failed: %s', name, e)

        # BUG_0317: credit the memories ACTUALLY rendered to the durable per-lesson `hints`
        # ledger (the memory bandit's reward denominator), mirroring the skill bump above. Only
        # weight-gated — the default-OFF deploy writes NOTHING new. memory_bare are the bare
        # vault-relative identities (post-cooldown, post-cap); resolve each to its vault
        # sidecar root and bump it (one lock, one atomic write via bump_hint_count). Placed
        # OUTSIDE inst._compression_lock — bump_hint_count takes only the module _stats_lock,
        # same discipline as the skill bump above. Best-effort; never breaks the hint path.
        if MEMORY_BANDIT_WEIGHT > 0.0 and memory_bare:
            try:
                from .stats import bump_hint_count
                for _rel in memory_bare:
                    _vr = self._resolve_vault_root(_rel)
                    if _vr is not None:                    # lesson still lives in a known vault
                        bump_hint_count(_vr, _rel)
                    self._bump_memory_mirror_hints(_rel)   # in-memory; avoids a disk re-scan
            except Exception as e:  # noqa: BLE001 — best-effort, never break the hint
                logger.debug('[MEMORY_HINT] %s: memory hint ledger bump failed: %s', name, e)

        # BUG_0311 + BUG_0617: book the posted hint for observability. Single choke
        # point — every non-empty hint passes through here, so this counts hints and
        # captures the exact char cost (token-waste proxy) of what the model received.
        # It also books hinted_this_session (BUG_0617) so the per-skill hint_loaded
        # attribution in record_skills_loaded sees THIS delivery. Placed BEFORE
        # _maybe_autoload_skills on purpose: the autoload load path (_maybe_autoload_skills
        # → pool.inject_skill → record_skills_loaded) must not see an autoload triggered
        # by the very hint whose booking would attribute it — under
        # skill_autoload_threshold=1 (config_handlers clamps max(1,val)) or the BUG_0469
        # relevance gate (first-hint autoload), a first-delivery autoload would otherwise
        # record the load while hinted_this_session is still empty and under-count.
        # Still AFTER hint_text is built (so len(hint_text) is real) and OUTSIDE inst._compression_lock
        # (record_hint takes _telemetry_lock only, which must not be held under the
        # engine-owned compression lock — same placement discipline as the BUG_0189 ledger
        # bump above). Deliberately BEFORE _finalize_inline_handle/_deliver below: nothing here
        # depends on delivery having happened, and the ordering above is the point. A telemetry
        # failure must NEVER break the hint path.
        try:
            _t = getattr(self._pool, 'telemetry', None)
            if _t is not None and hasattr(_t, 'record_hint'):
                _t.record_hint(
                    name,
                    job.get('agent_class'),
                    len(memory_bare),
                    len(skill_names),
                    len(hint_text),
                    skill_names=skill_names,
                )
        except Exception as e:  # noqa: BLE001 — best-effort, never break the hint path
            logger.debug('[MEMORY_HINT] %s: hint telemetry failed: %s', name, e)

        # BUG_0263: auto-load a skill that keeps getting hinted but was never loaded. This is
        # a NEW side effect alongside the BUG_0225 recurrence marker (the marker is rendered in
        # the hint_text already and stays unchanged). Best-effort and placed OUTSIDE the
        # inst._compression_lock block above (inject_skill takes _queue_lock + _telemetry_lock,
        # whose established order is to run without the engine-owned compression lock held),
        # and AFTER the counts/loaded snapshot so this delivery reflects prior state. A failure
        # here must never break the hint path — _maybe_autoload_skills swallows all exceptions.
        self._maybe_autoload_skills(inst, name, skill_names, skill_counts, loaded, settings,
                                    skill_scores)

        self._finalize_inline_handle(job, inst, name, hint_text)

        # tier7 (top-1): record the per-skill hint→load conversion event (additive, gated).
        # Purely observability — no feedback into hinting/thresholds/emission. No-op when
        # SKILL_CONVERSION_METRIC is off (default), so the default deploy is byte-identical.
        if SKILL_CONVERSION_METRIC and skill_names:
            self._record_skill_conversion(name, job.get('turn', -1), skill_names,
                                         skill_counts, loaded)

    def _maybe_autoload_skills(self, inst, name: str, skill_names: List[str],
                              skill_counts: Dict[str, int], loaded: set, settings: dict,
                              scores: Optional[Dict[str, float]] = None) -> None:
        """BUG_0263: auto-load a skill that keeps getting hinted but was never loaded.

        For each skill hinted this turn whose session hint-count has reached
        ``skill_autoload_threshold`` and which is not already active on the instance,
        delegate to ``AgentPool.inject_skill`` — the same path a real ``load_skill`` call
        uses — so the skill actually lands in the conversation instead of only being named
        in a warning header. The counts / loaded snapshot came from the locked block in
        ``_process_job``; ``loaded`` is already lower-cased.

        BUG_0469: when the ``skill_relevance_gate`` toggle is ON, the fixed count-threshold
        is replaced by a per-turn relevance/recency gate — a not-yet-loaded skill is
        auto-loaded when its matcher relevance score (``scores``, threaded from
        ``_match_skills_for_hint``) is >= ``skill_relevance_band`` OR its session hint-count
        has reached ``REPEAT_BAR`` (the recency OR-branch). When the toggle is OFF (the
        default) the count-threshold path below runs verbatim, so the default deploy is
        byte-identical. ``scores`` defaults to None and is never read on the OFF path.

        Best-effort by design: the whole thing is gated on ``skill_autoload_enabled`` and
        every per-skill ``inject_skill`` call is individually guarded so a single bad skill
        (missing manager, load error, not found) can never break the hint-delivery path.

        BUG_0284 observability: a failed auto-load is logged at WARNING (not INFO) and
        counted in ``skill_autoload_failed_by_reason`` (``skill_not_found`` / ``disabled``
        / ``exception``). This is pure observability — no load behavior changes. A success
        logs at INFO and increments nothing, so an unchanged counter alongside rising hint
        counts localises the failure to upstream of ``inject_skill``.
        """
        if not skill_names or not settings.get('skill_autoload_enabled', True):
            return

        if bool(settings.get('skill_relevance_gate', False)):
            # BUG_0469 ON path — replaces the count-threshold with relevance/recency.
            # Band clamped defensively (mirrors _settings() and the config handler) so a bad
            # value can never widen the gate past [0,1] or raise into the hint path.
            try:
                band = max(0.0, min(1.0, float(settings.get('skill_relevance_band', 0.5))))
            except (TypeError, ValueError):
                band = 0.5
            for n in skill_names:
                if n.lower() in loaded:                       # no-double-load guard #2
                    logger.info('[MEMORY_HINT] %s: not auto-loading skill %r '
                                '(relevance gate: already loaded)', name, n)
                    continue
                score = (scores or {}).get(n, 0.0)
                hints = skill_counts.get(n, 0)
                if score >= band or hints >= REPEAT_BAR:
                    self._inject_autoloaded_skill(name, n, hints)
                else:
                    # INFO (not DEBUG): the band is shipped untuned (0.5) and this line is
                    # what makes band A/B-tuning observable against SKILL_CONVERSION_METRIC.
                    logger.info('[MEMORY_HINT] %s: relevance gate skip %r '
                                '(score=%.3f band=%.2f hints=%d < repeat_bar=%d)',
                                name, n, score, band, hints, REPEAT_BAR)
            return

        threshold = settings.get('skill_autoload_threshold', 3)
        for n in skill_names:
            if skill_counts.get(n, 0) < threshold or n.lower() in loaded:
                # BUG_0263 observability: the below-threshold / already-loaded skip was
                # silent — record WHY a hinted skill was NOT auto-loaded so the
                # "hinted N×, 0 loads" root-cause question is closable. INFO makes
                # it visible at production log level (tier7 §(c)). Pure logging:
                # `continue` + counters unchanged.
                logger.info('[MEMORY_HINT] %s: not auto-loading skill %r '
                             '(hints=%d, threshold=%d, loaded=%s)',
                             name, n, skill_counts.get(n, 0), threshold, n.lower() in loaded)
                continue
            self._inject_autoloaded_skill(name, n, skill_counts.get(n, 0))

    def _inject_autoloaded_skill(self, name: str, n: str, hints: int) -> None:
        """Best-effort inject ONE hinted skill via ``pool.inject_skill``, then classify and
        log the outcome. Shared by the BUG_0263 count-threshold path and the BUG_0469
        relevance/recency gate so the two branches carry a single load path (byte-identical
        behavior). Never raises — every inject_skill failure / status is swallowed and
        counted so a bad skill cannot break the hint-delivery path."""
        try:
            status, _re_enabled = self._pool.inject_skill(name, n)
        except Exception as e:  # noqa: BLE001 — best-effort, never break the hint path
            reason = 'exception'
            with _AUTOLOAD_FAILURE_LOCK:
                skill_autoload_failed_by_reason[reason] += 1
            logger.warning('[MEMORY_HINT] %s: skill auto-load FAILED for %r '
                           '(reason=%s, hints=%d): %s',
                           name, n, reason, hints, e)
            return
        if status == 'failed':
            # inject_skill returns one 'failed' for several causes (not-found,
            # disabled-not-loadable, missing skill_manager/instance, and a
            # load_full_instructions error it swallows internally — full split
            # documented at the module-level skill_autoload_failed_by_reason
            # comment). The only distinction readable from the returned status is
            # disabled-vs-everything-else, via this READ-ONLY skill-manager query
            # — no load-path or registry change; the query is itself guarded so a
            # broken skill_manager can never raise into the hint path.
            reason = 'skill_not_found'
            try:
                sm = getattr(self._pool, 'skill_manager', None)
                if sm is not None and sm.is_skill_disabled(n):
                    reason = 'disabled'
            except Exception:  # noqa: BLE001 — classification must never raise
                pass
            with _AUTOLOAD_FAILURE_LOCK:
                skill_autoload_failed_by_reason[reason] += 1
            logger.warning('[MEMORY_HINT] %s: skill auto-load FAILED for %r '
                           '(reason=%s, status=%s, hints=%d)',
                           name, n, reason, status, hints)
        else:
            logger.info('[MEMORY_HINT] %s: auto-loaded repeatedly-hinted skill %r '
                        '(status=%s, hints=%d)', name, n, status, hints)

    def _record_skill_conversion(self, name: str, turn: int, skill_names: List[str],
                                 skill_counts: Dict[str, int], loaded: set) -> None:
        """tier7 (top-1): record a per-skill hint→load CONVERSION event (additive, gated).

        Purely observability: for each skill hinted this turn, update the module-level
        ledger (first-hint turn, running total-hints, first-observed-loaded turn). This is
        what lets a periodic summary report "loads within N turns / total hints" — the
        conversion signal the open-loop matcher lacks. NEVER feeds back into hinting,
        thresholds, the bandit, or hint emission. No-op when the caller's
        SKILL_CONVERSION_METRIC gate is off, so the default deploy is byte-identical.
        ``loaded`` is the lower-cased set of skills loaded on this instance at hint time
        (a "first-observed-loaded" sample — a load landing between two hints is caught at
        the next hint; acceptable for a lightweight metric). Best-effort: a ledger hiccup
        must never break the hint path.
        """
        global _CONVERSION_EVENTS
        try:
            should_emit = False
            with _CONVERSION_LEDGER_LOCK:
                rec = _CONVERSION_LEDGER.setdefault(name, {})
                for n in skill_names:
                    key = str(n).lower()
                    e = rec.setdefault(key, {'first_hint_turn': None, 'total_hints': 0,
                                            'load_turn': None, 'loaded': False})
                    e['total_hints'] = int(e.get('total_hints', 0)) + 1
                    if isinstance(turn, int) and turn > 0:
                        if e['first_hint_turn'] is None or turn < e['first_hint_turn']:
                            e['first_hint_turn'] = turn
                        if key in loaded and e['load_turn'] is None:
                            e['load_turn'] = turn
                            e['loaded'] = True
                _CONVERSION_EVENTS += 1
                should_emit = (_CONVERSION_EVENTS % _CONVERSION_SUMMARY_EVERY == 0)
            if should_emit:
                self._emit_conversion_summary()
        except Exception as e:  # noqa: BLE001 — best-effort, never break the hint path
            logger.debug('[MEMORY_HINT] %s: conversion ledger update failed: %s', name, e)

    def summarize_skill_conversion(self, window: int = _CONVERSION_WINDOW_TURNS) -> Dict[str, dict]:
        """tier7 (top-1): per-skill hint→load conversion summary (loads within ``window``).

        Aggregates the module-level ledger across instances. For each skill returns
        ``{'total_hints', 'converted_instances', 'instances_hinting', 'conversion_rate'}``
        where a (instance, skill) counts as *converted* when the skill was first observed
        loaded within ``window`` turns of its first hint (``load_turn - first_hint_turn <=
        window``). Pure read-only / observability — never mutates the ledger and never
        affects hinting. Returns ``{}`` when nothing has been recorded (metric off / no
        hints yet).
        """
        with _CONVERSION_LEDGER_LOCK:
            snapshot = {inst: {s: dict(e) for s, e in skills.items()}
                       for inst, skills in _CONVERSION_LEDGER.items()}
        agg: Dict[str, dict] = {}
        for skills in snapshot.values():
            for s, e in skills.items():
                a = agg.setdefault(s, {'total_hints': 0, 'converted_instances': 0,
                                       'instances_hinting': 0})
                a['total_hints'] += int(e.get('total_hints', 0))
                a['instances_hinting'] += 1
                ft, lt = e.get('first_hint_turn'), e.get('load_turn')
                if lt is not None and ft is not None and (lt - ft) <= window:
                    a['converted_instances'] += 1
        for s, a in agg.items():
            a['conversion_rate'] = (round(a['converted_instances'] / a['instances_hinting'], 3)
                                    if a['instances_hinting'] else 0.0)
        return agg

    def _emit_conversion_summary(self) -> None:
        """tier7 (top-1): log a periodic top-N skill hint→load conversion summary.

        Called from :meth:`_record_skill_conversion` every ``_CONVERSION_SUMMARY_EVERY``
        recorded hint events (only when the metric is on). Emits the top-5 skills by
        total-hints with their "within N turns" conversion rate. Pure observability — a
        log line only, never affects the hint path.
        """
        summary = self.summarize_skill_conversion(window=_CONVERSION_WINDOW_TURNS)
        if not summary:
            return
        top = sorted(summary.items(), key=lambda kv: -kv[1]['total_hints'])[:5]
        parts = [f"{s}: rate={v['conversion_rate']:.2f} hints={v['total_hints']} "
                 f"conv={v['converted_instances']}/{v['instances_hinting']}"
                 for s, v in top]
        logger.info('[MEMORY_HINT] skill hint→load conversion (window=%d turns, top-5 by hints): %s',
                    _CONVERSION_WINDOW_TURNS, '; '.join(parts))

    def _recall_signals(self):
        """BUG_0428: build the recency + importance maps + weights for the cross-session
        recall blend (memory_hint/matcher.py).

        * recency — ``0.5 ** (age_days / half_life)`` per lesson, from each vault index's
          file mtime (a recently-acted-on signal).
        * importance — ``min(1.0, (reads + hints) / scale)`` per lesson, from the merged
          ledger mirror (load-hit frequency).

        Missing values → 0.0 (no signal). Best-effort: any failure yields empty maps so
        the blend degrades to pure relevance (never raises into the recall pipeline).
        """
        weights = dict(settings.MEMORY_HINT_RECALL_WEIGHTS)
        recency: Dict[str, float] = {}
        importance: Dict[str, float] = {}
        try:
            half_life = float(settings.MEMORY_HINT_RECENCY_HALF_LIFE_DAYS)
            scale = float(settings.MEMORY_HINT_IMPORTANCE_SCALE)
            now = time.time()
            with self._index_lock:
                for _root, idx in self._vault_indexes.items():
                    for rel, mtime in idx.mtimes.items():
                        age_days = max(0.0, (now - mtime) / 86400.0)
                        recency[rel] = 0.5 ** (age_days / half_life) if half_life > 0 else 0.0
            if not self._memory_stats_ready:
                self._refresh_memory_stats()
            with self._memory_bandit_lock:
                stats = dict(self._memory_stats)
            if scale > 0:
                for rel, entry in stats.items():
                    if not isinstance(entry, dict):
                        continue
                    hits = int(entry.get('reads', 0) or 0) + int(entry.get('hints', 0) or 0)
                    importance[rel] = min(1.0, hits / scale)
        except Exception as e:  # noqa: BLE001 — best-effort: degrade to pure relevance
            logger.debug('[MEMORY_HINT] recall signals failed: %s', e)
        return recency, importance, weights

    def _match_memories(self, job: dict, settings: dict, inst) -> 'tuple[List[str], List[str]]':
        """Memory sub-pipeline: the existing specificity gate over the lesson index.

        Returns ``(bare_paths, display_paths)`` — both empty when nothing fires. The
        bare paths are the vault-relative identities used for bookkeeping (dedup /
        cooldown); the display paths are the ABSOLUTE strings shown in the hint. This
        method is a VERBATIM move of the former inline gate in ``_process_job``: every
        early ``return`` became ``return [], []`` so a strong skill match can still fire
        on a turn with no memory match (plan §3.1c/§D1). The skill score scale is NEVER
        fed into the floor/gap/noise arithmetic here.
        """
        name = job['instance_name']
        query = job['query']

        # Match against the current index snapshot, and capture an ORDERED snapshot of
        # the vault roots in the SAME lock block. Display resolution later uses this
        # snapshot (not the live dict) so a concurrent rescan can't change iteration
        # order or drop a vault between scoring and display — keeping "first vault wins"
        # consistent between the scored file and the displayed absolute path.
        recency, importance, recall_weights = self._recall_signals()
        with self._index_lock:
            matches = self._matcher.match(query, recency=recency, importance=importance,
                                          weights=recall_weights)
            roots_snapshot = list(self._vault_indexes.keys())
        if not matches:
            # Log only the query length — never the raw text (sensitive data).
            logger.debug('[MEMORY_HINT] %s: no matches (query_len=%d)', name, len(query))
            return [], []

        # Self-calibrating specificity gate (replaces the fixed-threshold check):
        #   1) signal floor — is there ANY real signal? (top1 < floor → skip)
        #   2) specificity gap — a SINGLE clear winner, not a diffuse tie?
        #      (top1 − top2 < GAP → skip; top2 = 0.0 for a lone match)
        #   3) noise gate — unchanged in effect: > MAX_HINTS_PER_TURN docs at/above
        #      the floor means the query is generic; skip (plan §8).
        scores = [score for _path, score in matches]  # matches already sorted desc
        top1 = scores[0]
        top2 = scores[1] if len(scores) > 1 else 0.0
        floor = self._current_floor(settings['threshold'])

        # Feed the EWMA on EVERY matched job (fire or skip) so the floor tracks
        # the corpus's own score distribution regardless of gate outcome.
        self._update_floor(top1)

        gap = top1 - top2
        if top1 < floor:
            logger.debug('[MEMORY_HINT] %s: gate top1=%.3f top2=%.3f gap=%.3f floor=%.3f → skip(floor)',
                         name, top1, top2, gap, floor)
            return [], []
        if gap < GAP:
            logger.debug('[MEMORY_HINT] %s: gate top1=%.3f top2=%.3f gap=%.3f floor=%.3f → skip(gap)',
                         name, top1, top2, gap, floor)
            return [], []

        strong = [(path, score) for path, score in matches if score >= floor]
        if len(strong) > MAX_HINTS_PER_TURN:
            logger.debug('[MEMORY_HINT] %s: gate top1=%.3f top2=%.3f gap=%.3f floor=%.3f → skip(noise) (%d strong)',
                         name, top1, top2, gap, floor, len(strong))
            return [], []

        logger.debug('[MEMORY_HINT] %s: gate top1=%.3f top2=%.3f gap=%.3f floor=%.3f → fire',
                     name, top1, top2, gap, floor)

        # Dedup: skip memories already read or recently hinted (under the instance lock).
        now = time.monotonic()
        cooldown = settings['cooldown_seconds']
        to_hint: List[str] = []
        skipped_read: List[str] = []
        skipped_cooldown: List[str] = []
        with inst._compression_lock:
            # Prune cooldown entries older than the cooldown window — they can no
            # longer affect the gate, so dropping them bounds the dict's growth.
            # (Same time.monotonic() clock as when entries were stamped.)
            expired = [p for p, ts in inst._recently_hinted.items() if now - ts >= cooldown]
            for path in expired:
                del inst._recently_hinted[path]

            for path, _score in strong:
                if path in inst._memories_read:
                    skipped_read.append(path)
                    continue
                last = inst._recently_hinted.get(path)
                if last is not None and (now - last) < cooldown:
                    skipped_cooldown.append(path)
                    continue
                to_hint.append(path)

        if not to_hint:
            logger.debug('[MEMORY_HINT] %s: all %d strong match(es) filtered out '
                         '(already_read=%s, in_cooldown=%s)',
                         name, len(strong), skipped_read or '-', skipped_cooldown or '-')
            return [], []

        # ``strong`` is already score-descending (inherited from matcher.match), so the
        # post-cooldown ``to_hint`` list keeps that order. Cap to the top-N entries
        # BEFORE building the hint text (the cap applies after the cooldown skip).
        # ── Memory-hint Thompson-Sampling value re-rank (BUG_0317) ──
        # Ranking-only: multiplies the cosine ``strong`` score by the shared base-rate-centred
        # multiplier via _value_rank, so it COMPOSES with the EWMA floor instead of re-gating.
        # Default OFF (MEMORY_BANDIT_WEIGHT=0.0) ⇒ the whole block is SKIPPED ⇒ to_hint flows to
        # the cap in matcher score-descending order ⇒ deploy-time behaviour byte-identical to
        # today. Reward = durable per-lesson reads/hints from the seeded _memory_stats mirror.
        # Never blank: admitted-empty keeps raw order; θ_max<1 precludes mass-suppression.
        # Runs OUTSIDE inst._compression_lock (the dedup block above is closed) and best-effort.
        if MEMORY_BANDIT_WEIGHT > 0.0:
            try:
                self._refresh_memory_stats()             # seed the merged ledger mirror once
                pbar = self._memory_pbar()
                theta_min = self._get_memory_bandit_bar()
            except Exception as e:                        # best-effort: neutral p̄=0 ⇒ rank-only no-op
                logger.debug('[MEMORY_HINT] %s: memory bandit ledger/bar unavailable: %s', name, e)
                pbar = 0.0
                theta_min = 0.0
            scores = {p: sc for p, sc in strong}          # to_hint ⊆ strong
            w = min(1.0, max(0.0, MEMORY_BANDIT_WEIGHT))  # 0 ⇒ raw order, 1 ⇒ full TS re-rank
            m0 = MEMORY_BANDIT_PRIOR_MASS
            m_floor = MEMORY_BANDIT_M_FLOOR

            def _memory_ledger(rel):                      # mirror entry → (reads, hints), guarded
                d = self._memory_stats.get(rel)
                if not isinstance(d, dict):               # corrupt/mock ROW → prior (0, 0)
                    d = {}
                return (int(d.get('reads', 0) or 0), int(d.get('hints', 0) or 0))

            try:
                to_hint = self._value_rank(to_hint, scores, _memory_ledger, pbar, theta_min,
                                           w, m_floor, m0)
            except Exception as e:                        # best-effort: keep raw order, never blank
                logger.debug('[MEMORY_HINT] %s: memory bandit re-rank failed (raw order): %s', name, e)
        max_entries = settings['max_entries']
        if max_entries > 0:
            to_hint = to_hint[:max_entries]

        # Display text only: resolve each vault-relative path to an ABSOLUTE file
        # path so the agent knows WHICH same-named lesson to read across multiple
        # vaults. Bookkeeping above (dedup / cooldown / _memories_read) already ran
        # on the bare rel_path identity and is left untouched — only what we SHOW
        # changes here. Pass the match-time root snapshot so display resolves against
        # the same vault set/order that produced the scores (see roots_snapshot above).
        display = [self._display_path(p, roots=roots_snapshot) for p in to_hint]
        return to_hint, display

    def _get_skill_metrics(self, sm, name: str, label: str) -> dict:
        """Best-effort skill metrics dict (never breaks the memory path, plan §D6).

        Returns ``sm.get_metrics()`` when it is a dict, else ``{}`` (mock / unavailable /
        malformed). ``label`` (e.g. ``'bandit'`` / ``'precision'``) only feeds the DEBUG
        line, so the two Gate-4 branches share one definition without drift.
        """
        try:
            metrics = sm.get_metrics()
        except Exception as e:                         # plan §D6 — never break the memory path
            logger.debug('[MEMORY_HINT] %s: %s metrics unavailable: %s', name, label, e)
            metrics = {}
        if not isinstance(metrics, dict):              # mock / exotic double → no-op
            metrics = {}
        return metrics

    def _filter_unresolvable_skill_names(self, names: List[str], sm) -> List[str]:
        """BUG_0678: keep only skill candidates that have a live-registry row.

        The keyword matcher index is rebuilt from ``get_all_metadata`` but
        ``SkillManager._rebuild_index`` SWALLOWS rebuild exceptions and keeps the
        previous index, while ``discover()`` clears the registry first. A failed
        rebuild therefore leaves a stale index over a fresh registry: a name that was
        dropped from the registry (dir archived/removed between scans) but survived in
        the old index is matched, is not in ``_disabled_names``, and renders as a
        loadable ``"Suggested skill:"`` the agent cannot actually load. This filter is
        the cheap containment: a candidate survives iff its lowercase form is in the
        lowercased ``sm.get_skill_names()`` set. It is a defensive invariant guard, not
        a fix for an observed defect (all four ticket-reported names were shown to be
        registered or a paraphrase — see .bug_tracker/BUG_0678).

        **Keyed on the registry, never on lesson-file existence.** The reverted
        BUG_0636 fix keyed a skill-emission guard on ``.agent_lessons`` file presence
        and wrongly demoted six live loadable skills; ``.agent_lessons`` memory is a
        different corpus entirely (it feeds ``_match_memories`` under a different
        header). See [[memory-hint-suggested-skill-may-be-lesson-file]].

        **Fail-open on ALL three shapes** — a missing ``get_skill_names`` attribute, a
        raise, or an EMPTY/uncallable result → keep every candidate and log at DEBUG.
        An empty registry is indistinguishable from "discovery not complete yet", so it
        must be read as *unknown*, not *nothing exists*: otherwise every MagicMock-backed
        test (whose ``get_skill_names`` auto-creates a value that ITERATES EMPTY) and any
        not-yet-discovered manager would have all skill hints blanked. ``_skill_block``
        stays a pure formatter — membership is decided here, once, at selection time.
        Never calls ``load_full_instructions`` / ``_resolve_skill_names`` (disk I/O + a
        re-enable side effect, forbidden in this background worker).
        """
        if not names:
            return list(names)
        getter = getattr(sm, 'get_skill_names', None)
        if getter is None:                              # fail-open: attribute missing
            logger.debug('[MEMORY_HINT] registry guard: skill_manager has no '
                         'get_skill_names → keeping all %d candidate(s) (reason=missing_attr)',
                         len(names))
            return list(names)
        try:
            registry = getter()
        except Exception as e:                          # fail-open: get_skill_names raised
            logger.debug('[MEMORY_HINT] registry guard: get_skill_names() raised (%s) '
                         '→ keeping all %d candidate(s) (reason=raises)', e, len(names))
            return list(names)
        try:
            registry_lower = {str(n).lower() for n in registry}
        except Exception as e:                          # fail-open: result not iterable
            logger.debug('[MEMORY_HINT] registry guard: could not read registry names '
                         '(%s) → keeping all %d candidate(s) (reason=uniterable)',
                         e, len(names))
            return list(names)
        if not registry_lower:                          # fail-open: empty/unknown registry
            logger.debug('[MEMORY_HINT] registry guard: get_skill_names() empty '
                         '→ keeping all %d candidate(s) (reason=empty_registry)', len(names))
            return list(names)
        kept = [n for n in names if str(n).lower() in registry_lower]
        dropped = [n for n in names if str(n).lower() not in registry_lower]
        if dropped:
            logger.debug('[MEMORY_HINT] registry guard: dropped %d unresolvable '
                         'candidate(s) with no live-registry row (reason=unregistered): %s',
                         len(dropped), dropped)
        return kept

    def _match_skills_for_hint(self, job: dict, settings: dict, inst) -> List[str]:
        """Skill sub-pipeline: an INDEPENDENT gate over ``SkillManager.match_skills``.

        Returns the skill names to suggest (score-descending, capped), or ``[]``. The
        gate is a self-calibrating **absolute junk guard + adaptive floor** (BUG_0041),
        then cooldown/loaded dedup (the cooldown is ``max(memory cooldown,
        SKILL_HINT_ENTRY_COOLDOWN_SECONDS)`` so skill repeats are never per-turn —
        BUG_0233), then a **relative noise gate** evaluated on the post-dedup survivors,
        then a **content gate** that drops candidates carried only by function/boilerplate
        words (BUG_0226), then a **precision re-rank** (Gate 4, BUG_0189 #5 —
        ranking-only, gated on ``SKILL_PRECISION_WEIGHT``; a no-op when it is off),
        then the entry cap.
        There is *no* specificity-gap requirement —
        multiple relevant skills are legitimate. All floor state is independent of the
        memory pipeline (different measure, different lock). A failure here can never
        break the memory path (plan §D6).
        """
        name = job['instance_name']
        # BUG_0469 Option A: clear the per-turn score stash up front. Every early `return []`
        # below (junk/floor/no-strong/cooldown/noise/content) then correctly leaves it empty
        # for _process_job's read — never a stale value carried over from a previous turn.
        self._last_skill_match_scores = {}
        if not settings['skill_suggestions']:          # master sub-toggle (plan §D7)
            return []
        sm = getattr(self._pool, 'skill_manager', None)
        if sm is None or not hasattr(sm, 'match_skills'):   # missing manager (defensive / tests)
            return []
        # Prefer the stats-returning variant so the length-corrected EWMA feed and the
        # DEBUG line can see the in-vocab token count (review findings 1 and 2).
        #
        # The stats method is validated by RESULT SHAPE, not by `callable()`: a bare
        # MagicMock auto-creates any attribute, so `callable(...)` is True and the 3-tuple
        # unpack raises ValueError — which the surrounding `except Exception` (plan §D6)
        # would swallow, silently returning [] and killing the hint in EVERY test that
        # uses the existing `_stub_skill_manager`. `isinstance(out[0], list)` is the real
        # discriminator, and the `if not matches` fallthrough degrades to the plain call
        # rather than swallowing the turn.
        #
        # On that fallback path n_in_vocab = 0 means "stats unavailable" — the correction
        # is then SKIPPED inside _update_skill_floor (norm = top1, pass-through), NOT
        # zeroed (which would pin the floor to SKILL_FLOOR_MIN).
        # Skill pipeline matches the skill-capped query, not the
        # (longer) memory query — its Σ-IDF normalization dilutes on length.
        skill_query = job.get('skill_query') or job['query']
        matches, n_tokens, n_in_vocab = [], 0, 0
        try:
            # Prefer pure-keyword stats so per-turn background hinting never hammers ApiSelector.
            kw_used = False
            kw_raw = getattr(sm, '_keyword_match_with_stats', None)
            if callable(kw_raw):
                out = kw_raw(skill_query)
                if isinstance(out, tuple) and len(out) == 3 and isinstance(out[0], list):
                    matches, n_tokens, n_in_vocab = out
                    kw_used = True
            if not kw_used:
                raw = getattr(sm, 'match_skills_with_stats', None)
                if callable(raw):
                    out = raw(skill_query)
                    if isinstance(out, tuple) and len(out) == 3 and isinstance(out[0], list):
                        matches, n_tokens, n_in_vocab = out
                if not matches:
                    matches = sm.match_skills(skill_query)     # [(name, score)] desc
        except Exception as e:                          # plan §D6 — never break the memory path
            logger.debug('[MEMORY_HINT] %s: skill match failed: %s', name, e)
            return []
        # Deterministic no-op guard for `MagicMock` pools (existing tests): a bare MagicMock's
        # match_skills returns a MagicMock, NOT a list → skip. If a test stubs match_skills to
        # return a REAL list, that is intentional and SHOULD be processed (the guard correctly passes).
        if not isinstance(matches, list):
            return []
        if not matches:
            return []

        # ── Gate 0: ABSOLUTE junk guard (BUG_0041) ───────────────────────────
        # Non-adaptive: bounds the worst case no matter what the EWMA has learned.
        top1 = matches[0][1]                            # match() returns score-descending
        if top1 < SKILL_JUNK_MIN:
            logger.debug('[MEMORY_HINT] %s: skill gate top1=%.4f junk_min=%.4f '
                         'tokens=%d in_vocab=%d → skip(junk)', name, top1,
                         SKILL_JUNK_MIN, n_tokens, n_in_vocab)
            return []

        # ── Adaptive floor, fed a LENGTH-CORRECTED score (BUG_0041) ──────────
        floor = self._current_skill_floor(settings.get('skill_threshold', 0.0))
        # Feed on EVERY matched job that clears the junk guard (fire or skip) so the
        # floor tracks the corpus's own score distribution regardless of gate outcome.
        self._update_skill_floor(top1, n_in_vocab)

        # ── Meta-phase suppression (BUG_0678) ────────────────────────────────
        # Auto-skill reflection is injected IN-LOOP (engine/auto_skill.py), so its
        # turns reach the same hint submit hook. Their prose is skill-name-dense and
        # describes PRIOR work, so the keyword corpus returns vocabulary-adjacent but
        # actionless matches — noise that the skill-protocol treats as mandatory to
        # act on, costing verify turns. Suppress skill suggestions for the reflection
        # tail, keyed on `_auto_skill_proposed` (set at reflection injection under the
        # compression lock; reset on instance reuse/recall → cannot leak across runs).
        # Placed AFTER the EWMA feed above so the adaptive floor still sees the turn
        # (the feed-on-every-matched-job contract); SKILLS ONLY — the memory path is untouched.
        # The early return leaves _last_skill_match_scores empty and skill_names == [],
        # so _process_job credits nothing: no cooldown bump, no counts bump, no ledger
        # bump, no telemetry skill count, no auto-load (selection-time drop, plan §3.2).
        if getattr(inst, '_auto_skill_proposed', False):
            logger.debug('[MEMORY_HINT] %s: skill suggestions suppressed '
                         '(reason=meta_phase) — reflection/ratings tail', name)
            return []

        if top1 < floor:
            logger.debug('[MEMORY_HINT] %s: skill gate top1=%.4f floor=%.4f tokens=%d '
                         'in_vocab=%d → skip(floor)', name, top1, floor, n_tokens, n_in_vocab)
            return []

        strong = [(n, s) for n, s in matches if s >= floor]
        if not strong:
            return []

        # BUG_0678: drop candidates with no backing live-registry row. The matcher
        # index can lag a changed registry when SkillManager._rebuild_index silently
        # fails (it keeps the previous index), so a name present in the index but
        # removed from the registry (skill dir archived between scans) would render as
        # a loadable "Suggested skill:" the agent cannot load. Placed HERE — before the
        # cooldown dedup and the noise gate's `len(to_hint)` count — so a phantom cannot
        # inflate that count and suppress a legitimate hint for a candidate that was never
        # going to be shown (same principle that puts the content gate last). Fail-open
        # on missing/raises/empty; see _filter_unresolvable_skill_names for the reason
        # this keys on the registry rather than lesson-file existence.
        _kept = self._filter_unresolvable_skill_names([n for n, _s in strong], sm)
        if len(_kept) < len(strong):
            _kept_set = set(_kept)
            strong = [(n, s) for n, s in strong if n in _kept_set]
            if not strong:
                return []

        now = time.monotonic()
        # BUG_0233: skill entries have their own repeat floor. The memory cooldown is a
        # re-read knob that can be set very low (5 s in the reporting session); using it
        # alone let one skill re-appear on nearly every turn. max() keeps a user's LONGER
        # cooldown authoritative.
        cooldown = max(settings['cooldown_seconds'], SKILL_HINT_ENTRY_COOLDOWN_SECONDS)
        to_hint, skipped_loaded, skipped_cd = [], [], []
        with inst._compression_lock:
            # Read _loaded_skill_names UNDER the lock: the engine main loop writes it cross-thread
            # (engine/core.py), so an unlocked read from this worker thread is a data race.
            # Matches how _memories_read / _recently_hinted are always accessed here.
            loaded = {str(x).lower() for x in (getattr(inst, '_loaded_skill_names', None) or [])}
            expired = [n for n, ts in inst._recently_skill_hinted.items() if now - ts >= cooldown]
            for n in expired:
                del inst._recently_skill_hinted[n]
            for n, _s in strong:
                if n.lower() in loaded:                 # already active this run (§D4)
                    skipped_loaded.append(n); continue
                last = inst._recently_skill_hinted.get(n)
                if last is not None and (now - last) < cooldown:
                    skipped_cd.append(n); continue
                to_hint.append(n)
        if not to_hint:
            logger.debug('[MEMORY_HINT] %s: all %d skill(s) filtered (loaded=%s, cooldown=%s)',
                         name, len(strong), skipped_loaded or '-', skipped_cd or '-')
            return []

        # ── Gate 2: RELATIVE noise gate, evaluated POST-dedup (BUG_0041) ───────
        # A diffuse/generic query lifts many skills over the low floor at once.
        # Listing them is spam, not a hint. Two properties matter:
        #   * RELATIVE, because `matches` is capped at _TOP_K = 10 (matcher.py:238) —
        #     an absolute count would re-suppress exactly the high-in-vocab queries
        #     this fix enables, and would break if _TOP_K or a cap= call changed.
        #   * POST-dedup (on to_hint, not on strong), because skills already loaded or
        #     in cooldown were never going to be shown — counting them suppresses a
        #     perfectly good hint for no reason.
        noise_max = max(SKILL_HINT_MAX_ENTRIES, int(len(matches) * SKILL_HINT_NOISE_RATIO))
        if len(to_hint) > noise_max:
            logger.debug('[MEMORY_HINT] %s: skill gate top1=%.4f floor=%.4f tokens=%d '
                         'in_vocab=%d → skip(noise) %d/%d after dedup (max=%d)',
                         name, top1, floor, n_tokens, n_in_vocab, len(to_hint),
                         len(matches), noise_max)
            return []

        # ── Gate 3: CONTENT gate (BUG_0226) ─────────────────────────────────
        # Deliberately LAST, after the noise gate, so the fire/skip decision, the
        # EWMA feed and the noise denominator are byte-identical to the pre-fix
        # behaviour — only WHICH names get shown changes. A candidate is dropped
        # when its only overlap with the turn is stopwords (`the`/`and`/`for`, or
        # the engineering boilerplate `add`/`existing`/`line`/...). See skill_gate.
        candidates = to_hint
        to_hint = filter_stopword_only_names(skill_query, candidates, sm)
        dropped = describe_dropped(skill_query, to_hint, candidates, sm)
        if dropped:
            logger.debug('[MEMORY_HINT] %s: content gate dropped stopword-only '
                         'match(es): %s', name, dropped)
        if not to_hint:
            logger.debug('[MEMORY_HINT] %s: content gate left no skill hint', name)
            return []

        # ── Gate 4: VALUE re-rank — Thompson-Sampling bandit (primary) or
        # precision demote (legacy fallback) ────────────────────────────────────
        # RANKING ONLY — the junk guard, adaptive floor, EWMA feed, noise denominator
        # and content gate above are byte-identical to the pre-fix behaviour (mirrors
        # BUG_0226's "scorer untouched" precedent). Placed AFTER the content gate (so it
        # sees only names that will actually render) and BEFORE the cap, so survivors
        # compete for the N slots on VALUE, not raw topicality. Exactly one branch runs:
        #   • bandit (SKILL_BANDIT_WEIGHT > 0.0): Thompson Sampling value re-rank with a
        #     bounded θ_min admission bar (default OFF; see _bandit_pbar / _sample_beta).
        #   • precision (SKILL_PRECISION_WEIGHT): the legacy BUG_0189 #5 demote re-rank,
        #     preserved VERBATIM below, so default behaviour is byte-identical to today.
        # Both share the best-effort get_metrics() guard: metrics unavailable / mock /
        # malformed ⇒ no re-rank (raw score order), never raise, never blank the hint.
        if SKILL_BANDIT_WEIGHT > 0.0:
            # ── Thompson-Sampling value re-rank (self-adapting) — per-candidate math now
            # shared with the memory pipeline via _value_rank (BUG_0316/0317); behaviour is
            # byte-identical to the pre-extraction block. posterior Beta(m0·p̄+s, m0·(1−p̄)+f),
            # s=min(loads,hints) (kept defensively: loads is now the agent_selected_loads
            # subset, not the total_loads superset — BUG_0356). Draw θ once, modulate by
            # M(θ)=clamp(θ/p̄, M_FLOOR, 1/M_FLOOR), blend W=min(1,weight), admit θ≥θ_min.
            # self-augmentation neutral (never value-ranked). Admitted-empty ⇒ raw order (never blank).
            metrics = self._get_skill_metrics(sm, name, 'bandit')
            scores = {n: s for n, s in strong}             # to_hint ⊆ strong
            pbar = self._bandit_pbar(metrics)
            try:
                theta_min = self._get_skill_bandit_bar()
            except Exception:                              # best-effort: admit-all on bar-read failure
                theta_min = 0.0
            # Positive observability (BUG_0712): the only positive "bandit ON" signal —
            # every other bandit-scope line is failure-debug. Fires iff weight > 0.0,
            # so the default-OFF deploy stays byte-identical (no line at all).
            logger.info('[MEMORY_HINT] %s: skill-bandit active weight=%.3f mode=%s theta_min=%.4f',
                        name, SKILL_BANDIT_WEIGHT,
                        'controller' if SKILL_BANDIT_CONTROLLER else 'rank-only', theta_min)
            m0 = SKILL_BANDIT_PRIOR_MASS
            m_floor = SKILL_PRECISION_FLOOR                # reuse demote floor — demote-only
            w = min(1.0, max(0.0, SKILL_BANDIT_WEIGHT))    # 0 ⇒ raw order, 1 ⇒ full TS re-rank

            def _skill_ledger(nm):                         # metric row → (loads, hints), guarded
                entry = metrics.get(nm)
                if not isinstance(entry, dict):            # corrupt/mock ROW → prior (0, 0)
                    entry = {}
                try:
                    return (int(entry.get('agent_selected_loads', 0) or 0),   # BUG_0356: deliberate loads
                            int(entry.get('hints', 0) or 0))
                except (TypeError, ValueError):            # malformed field → prior (0, 0)
                    return 0, 0

            try:
                to_hint = self._value_rank(to_hint, scores, _skill_ledger, pbar, theta_min,
                                           w, m_floor, m0, neutral_keys={'self-augmentation'})
            except Exception as e:                         # best-effort: keep raw order, never blank
                logger.debug('[MEMORY_HINT] %s: bandit re-rank failed (raw order): %s', name, e)
        elif SKILL_PRECISION_WEIGHT:                       # legacy Gate-4 fallback (default today)
            metrics = self._get_skill_metrics(sm, name, 'precision')
            scores = {n: s for n, s in strong}             # name -> scorer score (all to_hint ⊆ strong)

            def _loads_hints(nm):
                entry = metrics.get(nm) or {}
                try:
                    # BUG_0356: precision reads the DELIBERATE agent_selected_loads counter
                    # (the subset of total_loads the agent/orchestrator chose on purpose), not
                    # the total_loads superset — otherwise harness auto-loads keep a generic
                    # skill at w≈1 and defeat the "shown-often-but-not-loaded" demotion.
                    return int(entry.get('agent_selected_loads', 0) or 0), int(entry.get('hints', 0) or 0)
                except (TypeError, ValueError):            # malformed field → neutral (0, 0)
                    return 0, 0

            K = SKILL_PRECISION_K
            floor_w = SKILL_PRECISION_FLOOR

            def _effective(nm):                        # score × demote weight (stable ties)
                loads, hints = _loads_hints(nm)
                den = hints + K
                w = max(floor_w, min(1.0, (loads + K) / den)) if den > 0 else 1.0
                return scores.get(nm, 0.0) * w
            to_hint = sorted(to_hint, key=_effective, reverse=True)

        max_entries = SKILL_HINT_MAX_ENTRIES            # plan §D3 cap (after dedup/cooldown)
        if max_entries > 0:
            to_hint = to_hint[:max_entries]
        # BUG_0469 Option A: stash the surviving scores for the caller. Every to_hint name is
        # a subset of `strong` (dedup/content/cap only ever remove candidates), so the lookup
        # is exact; .get defaults to 0.0 only as a belt-and-braces guard. The public return
        # stays a plain List[str], so the 18 existing bandit/precision test call sites (which
        # unpack a list) remain byte-identical. Read once by _process_job, never persisted.
        _score_by_name = {n: s for n, s in strong}
        self._last_skill_match_scores = {n: _score_by_name.get(n, 0.0) for n in to_hint}
        logger.debug('[MEMORY_HINT] %s: skill hint fire → %s', name, to_hint)
        return to_hint

    def _skill_block(self, names: List[str],
                     skill_counts: Optional[Dict[str, int]] = None,
                     loaded: Optional[set] = None,
                     autoload_threshold: int = 3) -> str:
        """Skill section of a combined hint ('' when empty). Skill names are short
        snake_case strings — no per-entry clipping needed.

        BUG_0469: the "hinted Nth time recently, not loaded" recurrence marker (BUG_0225)
        has been REMOVED. The suffix was judged pure per-tool-call noise, and the
        repetition→load signal it made visible is fully carried by the auto-load gate
        (BUG_0263 / BUG_0469), not by hint text. ``skill_counts`` / ``loaded`` /
        ``autoload_threshold`` are retained in the signature for call-site stability
        (``_build_combined`` / ``_process_job`` unchanged) but are now intentionally unused
        here — pruning them would touch a shared signature for zero functional benefit.

        Delivery note: without the marker, repeated hints of the SAME skill landing in one
        undrained drain window are byte-identical and collapse to a single queued warning
        via ``_queue_tool_warning``'s identical-string dedup. That window is ~1 turn and a
        skill's re-hint floor is SKILL_HINT_ENTRY_COOLDOWN_SECONDS (>= 30 min), so the
        collapse is only exercised by cooldown-clearing tests; load behavior is unaffected
        (the auto-load count bump happens before and independent of this dedup).

        tier7 §(c) top-1: only the single top-scoring skill (``names[0]`` — the list is
        already sorted by Gate-4 effective score) is rendered. The rest are dropped
        from the hint to cut weak-signal noise; they still pass Gate-4 but the
        quality-bar rule (P2) says surface ONE, gate the rest. ``_process_job``
        canonicalizes the list to this same top-1 before all attribution / auto-load
        bookkeeping, so only the rendered skill is ever counted or loaded.
        """
        if not names:
            return ''
        n = names[0]
        return f"Suggested skill: {n}"

    def _build_combined(self, memory_display: List[str], skill_names: List[str],
                        skill_counts: Optional[Dict[str, int]] = None,
                        loaded: Optional[set] = None,
                        memory_hubs: Optional[List[Optional[List[str]]]] = None,
                        autoload_threshold: int = 3) -> str:
        """Merge the two sub-pipelines into ONE hint string (plan §D5).

        Memory-only output is BYTE-IDENTICAL to the legacy ``_build_hint`` result; a
        skill-only hint gets the ``[MEMORY HINT]`` umbrella tag so log/UI filtering keyed
        on that tag still catches it. ``skill_counts`` / ``loaded`` (BUG_0225) drive the
        per-line recurrence marker and are optional (default ``None`` → no marker).
        ``memory_hubs`` (Feature B) is an optional list index-aligned with
        ``memory_display``; it only adds per-line hub breadcrumbs when present.
        ``autoload_threshold`` (tier7 §(c)) is threaded to ``_skill_block`` so the
        recurrence marker can state count-vs-threshold for below-threshold skills.
        """
        mem_block = self._build_hint(memory_display, memory_hubs)   # '' if empty
        skill_block = self._skill_block(skill_names, skill_counts, loaded,
                                       autoload_threshold)           # '' if empty
        if mem_block and skill_block:
            return mem_block + '\n' + skill_block      # both sections, memory first (stable order)
        if mem_block:
            return mem_block                           # memory-only → BYTE-IDENTICAL to today's output
        if skill_block:
            return '[MEMORY HINT] ' + skill_block      # skill-only → umbrella tag + skill block
        return ''

    def _display_path(self, rel: str, roots: Optional[List[Path]] = None) -> str:
        """Resolve a vault-relative lesson path to an ABSOLUTE display string.

        Resolution order (see :meth:`_vault_root_for`): the recorded rel → root map
        first — the root captured at index-build time, emitted as an absolute path
        EVEN IF the file has since moved or been deleted (a correct-root stale path
        beats a fabricated session-relative one) — then the first-hit-wins ``is_file()``
        walk over the candidate vault roots as a last resort. Only for a rel unknown to
        both does it fall back to ``rel`` unchanged. Best-effort; never crashes.

        Args:
            rel: Vault-relative lesson path (bare identity used by bookkeeping).
            roots: Ordered snapshot of vault roots captured at match time. When given,
                the fallback walk uses THIS list instead of the live ``self._vault_indexes``
                dict — so a concurrent rescan can't change iteration order or drop a
                vault between scoring and display (keeps first-vault-wins consistent).
                When omitted, falls back to the live dict under ``_index_lock``.

        NOTE: only the DISPLAYED text changes here — dedup / cooldown / read-tracking
        all key on the bare vault-relative identity (see :meth:`on_memory_read`).
        """
        rel = str(rel)
        # Vault indexes store rel_paths in POSIX form (as_posix()); normalize so
        # joining against a Windows root resolves correctly.
        normalized = rel.replace('\\', '/')
        try:
            root = self._vault_root_for(normalized, roots)
            if root is not None:
                return str(root / normalized)
        except Exception as e:  # noqa: BLE001 — best-effort, never raise
            logger.debug('[MEMORY_HINT] _display_path failed for %s: %s', rel, e)
        return rel

    def _build_hint(self, paths: List[str], hubs: Optional[List[Optional[List[str]]]] = None) -> str:
        """Deterministic hint text listing the matched memory paths (plan §3.3).

        ``paths`` are ABSOLUTE display paths (resolved from vault-relative identities
        by :meth:`_display_path`); they are expected to already be capped to the top-N
        entries by the caller, and each entry's text is truncated to
        ``HINT_ENTRY_MAX_CHARS`` for readability. Bookkeeping identity stays
        vault-relative — only the displayed text here is absolute.

        ``hubs`` (Feature B) is an optional list index-aligned with ``paths`` giving
        each hinted leaf's cluster-hub slug(s) (a ``List[str]``, or ``None``/empty for a
        non-clustered leaf). When provided, a breadcrumb `` (hub: #s1, #s2)`` is
        appended to that leaf's line — a navigation aid only, never a
        scoring/gate change. A single-hub leaf renders `` (hub: #s1)``, byte-identical
        to the legacy form. When ``hubs`` is omitted or every entry is empty, output
        is BYTE-IDENTICAL to the legacy render. The breadcrumb is appended AFTER
        clipping so a long path can never truncate it.
        """
        if not paths:
            return ''
        header = f'[MEMORY HINT] Relevant memories you may want to re-read ({len(paths)}) — files to read_file, not load_skill targets:'

        def _clip(p: str) -> str:
            p = str(p)
            if len(p) > HINT_ENTRY_MAX_CHARS:
                return p[:HINT_ENTRY_MAX_CHARS - 1] + '…'
            return p

        lines = []
        for i, p in enumerate(paths):
            line = f"  - {_clip(p)}"
            hub = hubs[i] if hubs is not None and i < len(hubs) else None
            if hub:
                slugs = [s.strip() for s in hub if s and s.strip()]
                if slugs:
                    line += ' (hub: ' + ', '.join('#%s' % s for s in slugs) + ')'
            lines.append(line)
        return header + '\n' + '\n'.join(lines)

    def _deliver(self, inst, name: str, hint_text: str, *, mode: str = 'deferred') -> None:
        """Queue the hint via the existing tool-warning path (NO user injection).

        mode tags the INFO delivery line for BUG_0382 observability so inline vs deferred
        counts stay comparable. Every _deliver call rides the deferred/turn-B tool-warning
        queue (the legacy non-inline path AND the inline peek-abandoned path), so the
        deferred counter is bumped here; the inline counter is bumped by the engine's peek
        when it claims a ready hint.
        """
        try:
            # BUG_0416: _deferred_delivered is an ATTEMPT counter kept for back-compat —
            # it does NOT prove the hint reached the model (inst gone / dedup / no drain).
            # _hint_queued is the honest "actually landed in _tool_warnings" counter; the
            # compression drain's _hint_drained_into_result is the "surfaced to model" one.
            self._deferred_delivered += 1
            from agent_cascade.operation_manager.path_security import _queue_tool_warning
            landed = _queue_tool_warning(self._pool, name, hint_text)
            if landed:
                self._hint_queued += 1
            logger.info('[MEMORY_HINT] %s: queued hint (mode=%s) (%d entries):\n%s',
                        name, mode, hint_text.count('\n  - '), hint_text)
        except Exception as e:  # noqa: BLE001 — best-effort delivery
            logger.warning('[MEMORY_HINT] delivery failed for %s: %s', name, e)

    # ── Read-tracking callback (wired to the ReadFile hook) ──────────────────

    def on_memory_read(self, instance_name: str, vault_root, rel_path: str) -> None:
        """Record that ``instance_name`` read a lesson (dedup + stats bump)."""
        try:
            from .stats import bump_read_count
            bump_read_count(vault_root, rel_path)
            if MEMORY_BANDIT_WEIGHT > 0.0:                # default-OFF ⇒ no mirror touch, no extra work
                self._bump_memory_mirror_reads(rel_path)
            inst = self._pool.get_instance(instance_name)
            actioned = False
            if inst is not None:
                with inst._compression_lock:
                    # BUG_0311: attribute a hint→read CONVERSION. A read counts as "actioned"
                    # only when it is the FIRST-EVER read of a lesson still in _recently_hinted
                    # (within the cooldown window): rel_path must be present in _recently_hinted
                    # AND ABSENT from _memories_read BEFORE this add. A re-read of an already-
                    # read lesson does NOT re-count, so total_memories_actioned counts distinct
                    # hinted lessons → memory_action_rate is a bounded fraction (≤1.0 per entry).
                    # _recently_hinted is a dict keyed by bare rel_path, so `in` is a key lookup.
                    # Caveat: _recently_hinted is cooldown-pruned, so a lesson read AFTER its
                    # hint expired from the window is under-counted (conservative).
                    actioned = (rel_path in getattr(inst, '_recently_hinted', {})) and \
                               (rel_path not in getattr(inst, '_memories_read', set()))
                    inst._memories_read.add(rel_path)
            # Emit the actioned event OUTSIDE the compression lock (record_* takes
            # _telemetry_lock only). Best-effort: a telemetry failure must never affect
            # the read — and the bump + read-set already completed above.
            if actioned:
                try:
                    _t = getattr(self._pool, 'telemetry', None)
                    if _t is not None and hasattr(_t, 'record_memory_actioned'):
                        _t.record_memory_actioned(instance_name, rel_path)
                except Exception as e:  # noqa: BLE001 — best-effort, never affect the read
                    logger.debug('[MEMORY_HINT] actioned telemetry failed for %s: %s', instance_name, e)
        except Exception as e:  # noqa: BLE001 — never affect the read itself
            logger.debug('[MEMORY_HINT] on_memory_read failed for %s: %s', instance_name, e)
