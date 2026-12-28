"""
Skill Manager — Central coordinator for skill discovery, loading and resolution.

Handles:
  - Scanning directories for SKILL.md files (discover)
  - Storing Tier 1 metadata in a registry
  - Loading full instructions on-demand (Tier 2)
  - Resolving load_skill arguments (list / AUTO / NONE)
"""

import copy as _copy
import datetime
import hashlib
import json as _json
import os as _os
import sys as _sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # No-op on Windows; we accept the limitation

from agent_cascade.log import logger
# Settings MODULE reference (not a constant import): the distinct-rater flag is read at CALL
# time so a flag flip / monkeypatch is observed immediately (BUG_0711). settings is already
# imported below, so this adds no new import edge.
from agent_cascade import settings as _ac_settings
from agent_cascade.prompts.dna import AUTO_SKILL_REFLECTION_PROMPT
from agent_cascade.settings import (AUTO_SKILL_AUTO_PROMOTE, AUTO_SKILL_MIN_TURNS, CANDIDATE_EVAL_INTERVAL_SECONDS,
                                    CANDIDATE_EXPIRY_POLICY, CANDIDATE_MAX_PENDING_DAYS, CANDIDATE_MIN_RATINGS,
                                    LOAD_SKILL_AUTO,
                                    LOAD_SKILL_NONE, MAX_AUTO_SKILLS_PER_CALL, SKILL_ACTIVE_MAX_CAP,
                                    SKILL_ACTIVE_MIN_CAP, SKILL_ACTIVE_TARGET_K, SKILL_ALWAYS_PROTECTED_DEFAULT,
                                    SKILL_ARCHIVE_COLD_DAYS,
                                    SKILL_CACHE_ACTIVE_ENABLED, SKILL_CACHE_COMMIT_ENABLED,
                                    SKILL_CACHE_MAX_EVICT_PER_TICK,
                                    SKILL_CACHE_PREFETCH_MIN_SCORE,
                                    SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN,
                                    SKILL_CACHE_PREFETCH_TOP_K, SKILL_CACHE_PROBATION_TTL_TURNS,
                                    SKILL_CACHE_TARGET_SIZE, SKILL_CACHE_TTL_SECONDS, SKILL_FAIR_WINDOW_TURNS,
                                    SKILL_HINT_USELESS_MIN,
                                    SKILL_MATCH_THRESHOLD, SKILL_WALLCLOCK_SECONDS_PER_TURN,
                                    SKILLS_DISABLED, parse_skill_always_protected)

from .cache_helper import compute_scan_signature
from .matcher import SkillMatcher, _TOP_K, _TOKEN_RE, skill_frontmatter_text
from .selector import ApiSelector
from .parser import parse_frontmatter, parse_skill_file
from .scoring import (CLASS_BAD, CLASS_PROTECTED, CLASS_UNPROVEN, CLASS_USEFUL, CLASS_USELESS,
                      eviction_rank_key, skill_classify, skill_score)
from .validator import validate_skill

# Scoring-gate constants (research §5/§7/§18). Phase C reads these as DEFAULTS for the rebalance
# and preview kwargs; the named settings + 6-seam exposure land in Phase E. Kept here (not in
# scoring.py) so a future settings module can override them without touching the pure functions.
_SKILL_SCORE_DEFAULTS = {
    'q0': 5.0,            # baseline quality (neutral midpoint of [0,10])
    'kq': 5,              # shrinkage strength K_q (= CANDIDATE_MIN_RATINGS)
    'n_half': 8,          # saturating-usage half-count
    'g_half': 20,         # load-waste penalty scale
    'r_floor': 0.5,       # recency floor (bounded tiebreaker, must stay < 1)
    'tau_turns': 200,     # activity-recency half-life in user-turns
    'dq': 0.5,            # quality gate width δ_q
    'n_min': 5,           # minimum ratings for a confident BAD/USEFUL call
    'fair_window_turns': 50,  # PROTECTED window: turns since last chance
}
_SKILL_MAX_EVICTIONS_PER_PASS_DEFAULT = 25  # D-SAFE safety cap; clamp [0, 1000]

# BUG_0711 (Option A′): ceiling on the distinct-rater set recorded per rating block. Ratier
# identity is audit + the distinct-rater floor input, not a billing ledger, so bounding it
# keeps a metrics file from growing unbounded across a skill's life while leaving n_eff far
# above any realistic n_min (5-20) even once saturated. Dedup is by key, so this caps the
# DISTINCT raters tracked, not the number of ratings.
_MAX_RATERS_TRACKED = 50


def _effective_rater_count(ratings: Dict[str, Any], *, flag_enabled: bool) -> int:
    """Effective rating count fed to the (unchanged-pure) scoring functions.

    ``flag_enabled`` (from ``settings.SKILL_DISTINCT_RATER``, read at call time) selects an
    effective count = number of DISTINCT raters instead of the raw rating count, so one
    rater's repeated ratings cannot satisfy ``n_min``. The flag read is passed in by the
    caller so the flag flip is visible within a single process.

    Backward-compat (byte-identical to pre-change behavior) whenever the distinct-rater path
    is unavailable: flag OFF, a legacy entry with no ``raters`` field, or an empty list all
    fall back to ``ratings['count']``.
    """
    if flag_enabled:
        raters = ratings.get('raters')
        if isinstance(raters, list) and raters:
            return len(raters)
    return int(ratings.get('count', 0) or 0)


def _stamp_rater_meta(rating_block: Dict[str, Any], rater_key: str, source: str) -> None:
    """Stamp distinct-rater provenance onto a rating block (aggregate OR per-version mirror).

    Appends ``rater_key`` to a bounded, deduped ``raters`` list (cap ``_MAX_RATERS_TRACKED``)
    and tallies ``source`` in a ``sources`` dict. This is the ONLY write-side site for rater
    identity; both ``ratings`` and ``ratings_by_version[<v>]`` get it so the aggregate
    classifier and the candidate gate can each compute a distinct-rater effective count.

    No-op when ``rater_key`` is empty: legacy or unsourced writes must NOT gain a ``raters``
    key, so they stay byte-identical to the pre-change schema and the consumer falls back to
    the raw ``count`` (backward-compat invariant).
    """
    if not rater_key:
        return
    raters = rating_block.get('raters')
    if not isinstance(raters, list):
        raters = []
    if rater_key not in raters and len(raters) < _MAX_RATERS_TRACKED:
        raters.append(rater_key)
    rating_block['raters'] = raters
    if source:
        sources = rating_block.get('sources')
        if not isinstance(sources, dict):
            sources = {}
        sources[source] = int(sources.get(source, 0)) + 1
        rating_block['sources'] = sources


# Phase C: absolute-gate classes. The absolute gate (research §9) evicts a skill when its class is
# one of these — regardless of cap headroom. This is the load-bearing "OR" in OR-composition and it
# is DELIBERATELY narrow: only BAD (clearly harmful + confident) and USELESS-past-window (neutral,
# not earning its keep). UNPROVEN is EXCLUDED from the GATE on purpose — it means "not enough evidence
# to call either way" and the gate never mass-evicts them (that would defeat the fair-chance window).
# USEFUL obviously never evicts. If the gate ever needs to widen, this tuple + its tests are the
# single change point.
# NOTE (BUG_0314, OD-4=a): the GATE and the CAP no longer share the same view of UNPROVEN. The
# value-driven CAP (see _VALUE_CLASSES) treats UNPROVEN as NON-valuable, so an unrated/low-evidence
# skill is cap-evictable; only the GATE keeps the "exploration" semantics. The gate itself is unchanged.
_ABSOLUTE_GATE_CLASSES = frozenset({CLASS_BAD, CLASS_USELESS})

# BUG_0314: the VALUE bar for the active-count cap. The desired active count is now driven by how many
# servable skills are VALUABLE (``PROTECTED`` or ``USEFUL``) — not by the touched count ``N_qualified``
# (which counted anything with a load or rating, including UNPROVEN, and pinned the target at max_cap).
# OD-4=a: UNPROVEN is retired from the cap here (it stays outside the gate). Flip to a-prime by adding
# CLASS_UNPROVEN — the single change point for manager.py, the preview mirror, and the tests (single
# source of truth).
_VALUE_CLASSES = frozenset({CLASS_PROTECTED, CLASS_USEFUL})

# Priority levels for duplicate skill name resolution:
# Higher number = higher priority (wins over lower)
_PRIORITY_SYSTEM = 1  # System/global skills (agents/global/skills/)
_PRIORITY_AGENT = 2  # Agent-specific skills (agents/*/skills/)
_PRIORITY_USER = 3  # User-defined skills (workspace/skills/)
_PRIORITY_CANDIDATE = 4  # Upgrade candidates (agents/global/candidates/) — strictly highest;
# a candidate ALWAYS wins the serving race while it exists, until the rating-based
# decision gate promotes or discards it.

# Human-readable tier labels keyed by the priority constants above. Used only by
# get_skill_copies() to annotate shadow-report lines; never consulted by
# the registration/serving path, so it cannot affect winner selection.
_TIER_LABELS = {
    _PRIORITY_SYSTEM: 'system',
    _PRIORITY_AGENT: 'agent',
    _PRIORITY_USER: 'user',
    _PRIORITY_CANDIDATE: 'candidate',
}

# Candidate storage: stable name-keyed dirs under agents/global/candidates/<name>/SKILL.md.
_CANDIDATES_DIR = Path('agents/global/candidates')

# Default durable skill-metrics store, relative to the process CWD (the repo root in
# production). AGENT_CASCADE_SKILLS_METRICS_FILE overrides it — tests point it at a per-test
# temp path so a pool built during a test can never flush onto the live store; unset or
# empty means "use the default".
_DEFAULT_METRICS_FILE = Path('agents/global/skills-metrics.json')

# Retries for deleting a candidate dir (Windows file-lock scenarios).
_CANDIDATE_DIR_RETRIES = 3

# Empty per-version rating entry (schema 1.2 ratings_by_version values). MUTABLE — every site that
# will mutate the entry must copy it (dict(_EMPTY_VERSION_RATING)) before writing to it.
_EMPTY_VERSION_RATING = {'count': 0, 'sum': 0.0, 'latest': None}


def _tmp_sibling(dst: Path) -> Path:
    """Unique sibling temp path for an atomic replace onto ``dst``.

    The name MUST be unique per writer (pid + random suffix). A fixed ``<name>.tmp`` is
    shared by every process writing the same target, so two concurrent writers interleave:
    the first ``os.replace`` consumes the temp file and the second raises ENOENT
    (WinError 2) — the metrics store is written by both the server and any test/CLI process
    that constructs a SkillManager. Keeping the temp file in the target's own directory is
    what makes ``os.replace`` atomic (same volume).
    """
    return dst.with_name(f'{dst.name}.{_os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')


def _atomic_write_text(dst: Path, content: str) -> None:
    """Atomically write ``content`` to ``dst`` via a unique sibling .tmp + os.replace.

    NOT a plain rename: os.replace is Windows-safe when the target already exists.
    """
    tmp_out = _tmp_sibling(dst)
    tmp_out.write_text(content, encoding='utf-8')
    _os.replace(str(tmp_out), str(dst))


def _iso_utc(ts: float) -> str:
    """Render a POSIX timestamp as an ISO-8601 UTC string (schema 1.3 ``last_used``)."""
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat()


def _iso_to_epoch(iso: str) -> float:
    """Parse an ISO-8601 timestamp (as stored in schema 1.3 ``last_used``) to a POSIX epoch.

    Naive values are assumed UTC (matching ``_iso_utc`` output). Raises on malformed input —
    callers that want best-effort behaviour wrap it in try/except.
    """
    dt = datetime.datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _is_explicit_skill_list(load_skill_value) -> bool:
    """Return True when a per-call load_skill value is an EXPLICIT skill list.

    Covers the two shapes callers/LLMs use to name specific skills:
      - a native Python list, e.g. ["docker", "httpx-connection-pooling"]
      - a JSON-encoded list string, e.g. '["docker"]' (LLMs sometimes emit this)
    Bare "AUTO"/"NONE"/None and any non-list string are NOT explicit lists —
    they fall through to auto-matching / no-skill handling instead.

    Canonical home of this predicate (BUG_0356): the engine gate and the skill
    ledger's agent-selected-load counting must agree on what counts as deliberate,
    so this single definition is imported by ``engine/system_agent.py`` rather than
    duplicated. Pure function — no manager state.
    """
    if isinstance(load_skill_value, list):
        return True
    if isinstance(load_skill_value, str) and load_skill_value.strip().startswith('['):
        try:
            return isinstance(_json.loads(load_skill_value), list)
        except (ValueError, TypeError):
            return False  # not valid JSON — treat as a plain string, not a list
    return False


# ── Task-aware skill cache: origin + inactive_reason vocabularies ───────────
# Additive metrics fields (schema 1.3, readers use .get(field, default)); kept here as the
# single source of truth so no call site invents a different spelling.
#   origin        — how a skill entered the active pool. Missing/None is treated as DEMAND.
#   inactive_reason — why an inactive skill is inactive, so the cache never auto-revives an
#                     operator-disabled skill and the UI can read it differently.
ORIGIN_DEMAND = 'demand'
ORIGIN_PROBATION = 'probation'
REASON_MANUAL = 'manual_disabled'
REASON_ENV = 'env_disabled'
REASON_CACHE = 'cache_evicted'


def _default_metrics_entry(status: str = 'active') -> dict:
    """Fresh per-skill metrics record (schema 1.3). Single source for the default shape so
    a future field addition happens in one place instead of being copy-pasted at every
    ``setdefault`` site. NOTE: the buffered mutators and a few read/eval sites use the bare
    counter skeleton from ``_fresh_metrics_entry()`` (which bypasses this helper), so every
    reader of these fields must use ``.get(field, default)`` — never assume this shape."""
    return {'total_loads': 0, 'by_version': {}, 'status': status,
            'last_activity_turn': None, 'last_load_turn': None, 'hints': 0,
            # Task-aware skill cache (additive; readers use .get(field, default)).
            # origin = 'demand' (agent loaded it) | 'probation' (speculative prefetch);
            # missing == demand. prefetched_turn = global activity-turn the skill was last
            # prefetched into probation (None unless origin==probation).
            'origin': None, 'inactive_reason': None, 'prefetched_turn': None,
            # BUG_0312 skill-evolution ledger (additive; no schema bump — readers use
            # .get(field, default)). promotions/discards = Gate B rating-gate outcomes
            # (evaluate_candidates), updates = candidate registered (SKILL.md rewrite /
            # version bump), transitions = lifetime promote/discard/disable/enable.
            'transitions': 0, 'promotions': 0, 'discards': 0, 'updates': 0,
            'aged_out_promotions': 0, 'aged_out_discards': 0,
            # BUG_0356: deliberate agent-selected loads — the SUBSET of total_loads that
            # the agent (or an orchestrator naming skills in call_agent) chose on purpose,
            # as opposed to harness auto-loads. The skill-hint precision demote + Thompson
            # bandit read THIS, not total_loads, so a generically auto-loaded skill no
            # longer games the "shown-often-but-not-loaded" penalty. Additive: readers use
            # .get('agent_selected_loads', 0).
            'agent_selected_loads': 0}


def _fresh_metrics_entry() -> dict:
    """Minimal fresh ledger entry for the buffered mutators (load / hint / rating).

    The bare counter skeleton, deliberately BYPASSING ``_default_metrics_entry`` (which
    seeds a full ``status``-bearing registry entry) so a skill the registry does not know
    about is not given a fabricated ``status``. Readers of the optional fields must use
    ``.get(field, default)``. Returns a fresh dict each call (never a shared mutable
    object, so ``setdefault`` sites cannot alias one entry onto many skills).
    """
    return {'total_loads': 0, 'by_version': {}}


def _priority_for_root(root: Path) -> int:
    """Map a scan root directory to its skill-tier priority.

    Derives the tier from path components (most specific check first):
      - .../agents/global/candidates → _PRIORITY_CANDIDATE (upgrade candidates, highest)
      - .../agents/global/skills     → _PRIORITY_SYSTEM (shared global store)
      - .../agents/<name>/skills     → _PRIORITY_AGENT
      - .../workspace/skills         → _PRIORITY_USER
      - anything else                → _PRIORITY_SYSTEM (default)

    Matching on path parts (rather than an explicit tier list) keeps
    ``discover(skill_paths)``'s signature unchanged and degrades gracefully to
    the system tier for unknown roots. The shared global store lives under
    agents/ but must keep SYSTEM (lowest) priority so per-agent and user skills
    still override it on name collision.
    """
    parts = [p.lower() for p in root.parts]
    if 'agents' in parts and parts[-1] == 'candidates':
        # agents/global/candidates holds live-serving upgrade candidates; the
        # candidate tier must beat every production tier while a candidate exists.
        return _PRIORITY_CANDIDATE
    if 'agents' in parts and parts[-1] == 'skills':
        # agents/global/skills is the shared global store, not an agent-specific one.
        if 'global' in parts:
            return _PRIORITY_SYSTEM
        return _PRIORITY_AGENT
    if 'workspace' in parts and parts[-1] == 'skills':
        return _PRIORITY_USER
    return _PRIORITY_SYSTEM


# Platform filtering: maps frontmatter platform names to sys.platform values
_PLATFORM_MAP = {
    'macos': 'darwin',
    'linux': 'linux',
    'windows': 'win32',
}


def _skill_matches_platform(frontmatter: dict) -> bool:
    """Check if a skill is compatible with the current OS.

    If 'platforms' field is absent or empty, skill is compatible with all.
    """
    platforms = frontmatter.get('platforms')
    if not platforms:
        return True
    if not isinstance(platforms, list):
        platforms = [platforms]
    current = _sys.platform
    for platform in platforms:
        normalized = str(platform).lower().strip()
        mapped = _PLATFORM_MAP.get(normalized, normalized)
        if current.startswith(mapped):
            return True
    return False


def rating_sort_key(name: str, avg: Optional[float]) -> tuple:
    """Canonical sort key for skill lists ordered by average rating.

    Rated skills first (highest average first), unrated last; name ascending tiebreak.
    """
    if avg is None:
        return (1, 0.0, name.lower())
    return (0, -avg, name.lower())


def _build_auto_skill_reflection_prompt(loaded_skill_names: Optional[List[str]],
                                        skill_manager=None) -> str:
    """Render the auto-skill reflection prompt (dna.py template) for injection.

    ``loaded_skill_names`` is rendered as one line per entry, or "(none)" when empty/None.
    Each line shows ONLY the skill name ("- name") — ratings are deliberately omitted so
    the model rates each skill on its actual performance this run rather than anchoring on
    a pre-existing average (see user directive to avoid rating bias in the reflection prompt).
    The skill-creation guide is NOT inlined (BUG_0677): the template carries only a
    load-on-demand pointer, so the sole remaining placeholder is ``{loaded_skills}``.
    .replace() (not str.format()) is kept so a loaded-skill name containing braces stays safe.
    """
    if loaded_skill_names:
        loaded_list = '\n'.join(f'- {name}' for name in loaded_skill_names)
    else:
        loaded_list = '(none)'
    return AUTO_SKILL_REFLECTION_PROMPT.replace('{loaded_skills}', loaded_list)


class SkillManager:
    """Manages skill discovery, registration and resolution.

    The registry stores Tier 1 metadata at startup for token efficiency.
    Full instructions (Tier 2) are loaded only when explicitly requested.
    """

    def __init__(self):
        self._skills_registry: Dict[str, Dict[str, Any]] = {}  # name -> parsed skill data
        self._matcher = SkillMatcher()
        # BUG_0699: True when the LAST _rebuild_index failed. build_index's atomic
        # swap keeps the previous index by design (BUG_0020 — never clear it), so a
        # failed rebuild can leave the shared index describing names the live
        # registry no longer contains (phantom skills). While this flag is set,
        # _keyword_match routes to _registry_fallback_match (registry-derived
        # scoring) instead of steering against stale data. Cleared by the next
        # successful rebuild. Plain bool — atomic under the GIL, not lock-guarded.
        self._matcher_index_invalid: bool = False
        self._write_lock = threading.RLock()
        self._cache_signature: Tuple = None
        self._cache_timestamp: float = 0.0
        self._cache_ttl: float = SKILL_CACHE_TTL_SECONDS  # from settings
        self._disabled_names: set = set(SKILLS_DISABLED)
        self._skill_paths: List[Path] = []  # stored for _ensure_discovered()
        # Servable name index, built once per discovery pass as a byproduct of the parse loop.
        # Keyed case-insensitively on both frontmatter name and directory name (first-wins).
        # It is a derived cache: NOT reset by invalidate_cache() (a status flip alone leaves it
        # valid); discover() rebuilds it whenever the scan signature changes. See discover().
        self._servable_index: Dict[str, Tuple[Path, dict]] = {}  # lower_name -> (SKILL.md Path, parsed)
        # EVERY on-disk copy per lowercased name (both frontmatter name and directory
        # name, mirroring the _servable_index keys), including shadowed lower-priority copies
        # that the registry and _servable_index each collapse to one winner. Built as a byproduct
        # of the same discover() parse loop as _servable_index (reuses the already-parsed dict;
        # zero extra I/O). Derived cache: NOT reset by invalidate_cache(); discover() rebuilds it
        # whenever the scan signature changes. Read only by get_skill_copies().
        self._all_skill_paths: Dict[str, List[Tuple[Path, dict]]] = {}

        # Metrics infrastructure (batched activation tracking)
        self._metrics_file = Path(_os.getenv('AGENT_CASCADE_SKILLS_METRICS_FILE')
                                  or _DEFAULT_METRICS_FILE)
        # C1: AGENT_CASCADE_SHARED_SKILLS_DIR redirects all write roots under one shared dir
        # (<dir>/skills, <dir>/candidates, <dir>/pending-skills). Unset -> attributes stay
        # unset and every getattr() fallback below keeps the agents/global/* defaults.
        from agent_cascade.settings import resolve_shared_skills_dir
        _shared = resolve_shared_skills_dir()
        if _shared is not None:
            self._production_skills_dir = _shared / 'skills'
            self._candidates_dir = _shared / 'candidates'
            self._pending_dir = _shared / 'pending-skills'
        self._metrics: Dict[str, Dict[str, Any]] = {}  # skill_name -> {total_loads, by_version}
        self._metrics_lock = threading.Lock()
        self._pending_flush_count = 0  # tracks buffered increments
        self._last_flush_time = time.monotonic()  # for timer-based flush
        self._FLUSH_THRESHOLD = 5  # flush after N pending increments
        self._FLUSH_INTERVAL = 30.0  # flush every N seconds (whichever comes first)
        # Durable cumulative user-turn clock (activity clock, research §15). Top-level field
        # in the metrics store; bumped once per user turn via bump_activity_turn() and read
        # back in _load_metrics(). Survives restart + session boundaries.
        self._global_activity_turns: int = 0
        # BUG_0312 durable global deletion counter. prune_stale_metrics removes metrics
        # entries outright, so a pruned skill leaves no per-skill record; this single
        # top-level ledger field (same clock pattern as global_activity_turns) is the only
        # way to count true deletions across restarts.
        self._pruned_total: int = 0
        # BUG_0647 provenance read off the loaded ledger ({generated_at, host_root}). None
        # when the file is absent or predates the provenance keys.
        self._metrics_provenance: Optional[Dict[str, Any]] = None
        self._load_metrics()  # load on startup

    # ── Metrics Persistence (Batched Writes) ────────────────────────────────

    def _ledger_host_root(self) -> str:
        """Repo root this metrics ledger belongs to, derived from ``_metrics_file``.

        The default ledger lives at ``<repo>/agents/global/skills-metrics.json``, so the root
        is two levels above the file (``parents[2]``). Single source of truth for the
        provenance ``host_root`` stamp written by ``_flush_metrics_to_disk`` and checked on
        ``_load_metrics``. Falls back to the file's own directory when the path has too few
        ancestors (e.g. a bare relative name), so it never raises.
        """
        try:
            return str(self._metrics_file.resolve().parents[2])
        except IndexError:
            return str(self._metrics_file.parent)

    def _load_metrics(self) -> None:
        """Load activation metrics from disk (best-effort)."""
        if not self._metrics_file.exists():
            return
        try:
            data = _json.loads(self._metrics_file.read_text(encoding='utf-8'))
            # Tolerate older schema versions (1.0/1.1): entries without
            # ratings_by_version fall back to the aggregate ratings at read time;
            # the next flush bumps the stored file to 1.2.
            # Schema 1.3: a persisted status=active entry supersedes the legacy 1.2-era
            # status=inactive for the same name (e.g. re-enabled after a manual edit of
            # the store) — keep only the latest record per lowercase name.
            _by_lower: Dict[str, Any] = {}
            for _name, _m in data.get('skills', {}).items():
                _by_lower[str(_name).lower()] = (_name, _m)
            self._metrics = {_orig: _m for _orig, _m in _by_lower.values()}
            # Durable activity clock (research §15): top-level cumulative user-turn counter.
            # Missing/absent (old files) → 0; the age helper treats 0 as "clock never advanced"
            # and degrades to wall-clock / PROTECTED rather than mass-evicting.
            self._global_activity_turns = int(data.get('global_activity_turns', 0) or 0)
            # BUG_0312 durable global deletion counter. Missing/absent (old files) → 0.
            self._pruned_total = int(data.get('pruned_total', 0) or 0)
            # Persisted status=inactive (schema 1.3) → exclude from discovery this startup.
            # (Env-var SKILLS_DISABLED already seeded _disabled_names in __init__; both are lowercase.)
            for _name, _m in self._metrics.items():
                if not isinstance(_m, dict):
                    continue
                if _m.get('status') == 'inactive':
                    self._disabled_names.add(str(_name).lower())
                elif _m.get('status') == 'active' and _m.get('inactive_reason') is not None:
                    # Normalize stale inactive_reason residue left on active skills.
                    _m['inactive_reason'] = None
            # BUG_0647 provenance: the writer stamps host_root (the checkout it belongs to)
            # and generated_at. Absent keys (pre-provenance files) → stored as None, no warn.
            self._metrics_provenance = {
                'generated_at': data.get('generated_at'),
                'host_root': data.get('host_root'),
            }
            # A present host_root that disagrees with this checkout's derived root means the
            # file likely belongs to another checkout (a stale/duplicate twin). Warn but still
            # load it — metrics are useful regardless, only the provenance is foreign.
            _file_host_root = self._metrics_provenance['host_root']
            _expected_host_root = self._ledger_host_root()
            if _file_host_root and _file_host_root != _expected_host_root:
                logger.warning(
                    '[SKILLS] skills-metrics.json host_root mismatch: file=%s expected=%s — '
                    'ledger may belong to another checkout; metrics loaded but provenance is foreign',
                    _file_host_root, _expected_host_root)
            logger.debug('[SKILLS] Loaded metrics for %d skills (schema %s)', len(self._metrics),
                         data.get('schema_version', 'unknown'))
        except Exception as e:
            logger.warning('[SKILLS] Failed to load metrics file: %s — starting fresh', e)
            self._metrics = {}

    def _maybe_flush_metrics(self) -> bool:
        """Decide whether the buffered metrics store must flush to disk.

        MUST be called while holding ``self._metrics_lock`` — it reads/writes the shared
        ``_pending_flush_count`` / ``_last_flush_time``. Callers bump ``_pending_flush_count``
        once per buffered mutation FIRST (``bump_skill_hints`` bumps it once per name, then
        decides once). Returns True when a flush is due (the pending count hit
        ``_FLUSH_THRESHOLD`` OR ``_FLUSH_INTERVAL`` seconds have elapsed); on flush it
        resets the pending counter and the last-flush stamp. The caller runs the actual
        ``_flush_metrics_to_disk()`` I/O OUTSIDE the lock.
        """
        now = time.monotonic()
        if (self._pending_flush_count >= self._FLUSH_THRESHOLD or
                (now - self._last_flush_time) >= self._FLUSH_INTERVAL):
            self._pending_flush_count = 0
            self._last_flush_time = now
            return True
        return False

    def _flush_metrics_to_disk(self) -> None:
        """Atomically write buffered metrics to disk with file-level locking.

        Uses fcntl.flock on POSIX for multi-process safety. On Windows, flock is a
        no-op — we accept the limitation and rely on os.replace() atomicity.
        Metrics are best-effort in multi-process scenarios.

        The temp file is uniquely named per writer (see ``_tmp_sibling``): the store is
        shared by the server, CLI and test processes, and a fixed temp name makes two
        concurrent flushes collide (the loser's ``os.replace`` fails with ENOENT).
        """
        tmp_path = None
        try:
            # Ensure parent directory exists before writing
            self._metrics_file.parent.mkdir(parents=True, exist_ok=True)

            tmp_path = _tmp_sibling(self._metrics_file)
            # Snapshot under lock (deep copy: nested per-skill dicts are shared with live state).
            # The tree is small JSON; copying is far cheaper than risking a torn write.
            with self._metrics_lock:
                # Schema 1.3 adds per-skill status (active|inactive) + last_used for skill
                # invalidation; 1.2 added per-version rating history (ratings_by_version).
                # Older files are bumped to 1.3 on the first flush. The durable activity clock
                # (global_activity_turns, research §15) is a NEW top-level field — no schema bump:
                # it's read via .get(..., 0) so old files load cleanly and per-skill
                # last_activity_turn rides along as an optional key. Snapshot under the lock.
                data = {'schema_version': '1.3',
                        'skills': _copy.deepcopy(self._metrics),
                        'global_activity_turns': self._global_activity_turns,
                        # BUG_0312 global pruned-deletion counter (top-level field, no schema
                        # bump — read via .get(..., 0)). Must be written explicitly here:
                        # _flush serializes only this fixed set of top-level keys, so a new
                        # top-level counter that is not added to this dict silently does not
                        # persist. Per-skill evolution counters ride inside self._metrics.
                        'pruned_total': self._pruned_total,
                        # BUG_0647 provenance (top-level, additive; no schema bump — readers
                        # use .get). generated_at = when this snapshot was written; host_root =
                        # the checkout this ledger belongs to, so a stale/foreign twin is
                        # detectable on load (see _load_metrics mismatch check).
                        'generated_at': _iso_utc(time.time()),
                        'host_root': self._ledger_host_root()}
                # Keep the in-memory provenance in sync with what was just written, so
                # metrics_source() never reports a stale generated_at (from the startup load)
                # next to a live file mtime on a long-running server. Written under the same
                # lock that guards _metrics, since it describes the snapshot just serialized.
                self._metrics_provenance = {'generated_at': data['generated_at'],
                                            'host_root': data['host_root']}

            # Open temp file for writing with exclusive lock (POSIX only)
            fd = _os.open(str(tmp_path), _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o644)
            try:
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_EX)  # no-op on Windows
                _os.write(fd, _json.dumps(data, indent=2).encode('utf-8'))
                _os.fsync(fd)
            finally:
                if _fcntl is not None:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                _os.close(fd)

            # Atomic rename (cross-platform via os.replace). On Windows the shared global
            # target may be held open by a concurrent process, so os.replace raises
            # PermissionError / OSError with winerror 32 (sharing violation) or 5 (access
            # denied). Metrics are best-effort and every flush rewrites the FULL snapshot,
            # so a lost flush self-heals on the next flush (see
            # [[windows-av-filelock-load-flake-signature-skip]]): retry a few times to
            # clear a momentary lock, but do NOT retry-to-win the race. Bounded to 3 total
            # attempts with two short backoffs (50ms, then 100ms); on the final attempt the
            # error propagates to the except below, which logs at debug and cleans up the
            # orphaned temp file. Non-transient OSErrors re-raise immediately.
            backoff = 0.05
            for attempt in range(3):
                try:
                    _os.replace(str(tmp_path), str(self._metrics_file))
                    break
                except OSError as exc:
                    transient = getattr(exc, 'winerror', None) in (32, 5) or isinstance(exc, PermissionError)
                    if not transient or attempt == 2:
                        raise
                    time.sleep(backoff)
                    backoff *= 2
        except Exception as e:
            logger.debug('[SKILLS] Failed to flush metrics to disk (best-effort, self-heals): %s', e)
            # Clean up this writer's temp file (never a shared name, so only ours can leak).
            try:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def prune_stale_metrics(self) -> None:
        """Remove metrics entries for skills that no longer exist anywhere.

        Builds the live set of skill names (registry keys + a recursive walk of every
        configured root, capturing both each SKILL.md's frontmatter name and its
        containing directory name), then deletes any ``_metrics`` key whose lowercase
        form is not in that live set. Disabled, platform-incompatible, INACTIVE-subfolder
        and candidate skills are all KEPT because their on-disk artifacts still exist.

        Safe to call when nothing is stale: it is a no-op and does NOT flush. A scan
        error while walking an EXISTING root aborts the prune entirely (nothing deleted)
        so a partial scan can never trigger deletion.
        """
        # Step 1: build the live name set. The registry snapshot is taken under the write
        # lock; the I/O-bound disk walk runs OUTSIDE it (before steps 2-3 acquire it again).
        live_set_lower = set()
        with self._write_lock:
            # Registry snapshot (names as registered, incl. candidates/disabled survivors).
            for name in self._skills_registry.keys():
                live_set_lower.add(str(name).lower())

        for root in self._skill_paths:
            if not root.exists():
                logger.debug('[SKILLS] Metrics prune: skill root missing, skipping: %s', root)
                continue
            try:
                # Recursive walk (rglob follows symlinks via is_dir()/exists(), matching
                # discover() behavior). A real I/O error aborts the whole prune.
                for skill_file in root.rglob('SKILL.md'):
                    if not skill_file.is_file():
                        continue
                    try:
                        parsed = parse_skill_file(skill_file)
                    except OSError as e:
                        # BUG_0033: transient I/O errors (e.g. Windows xdist "Bad file descriptor")
                        # are not actionable — log at DEBUG to avoid polluting CI output.
                        logger.debug('[SKILLS] Metrics prune: I/O error reading %s: %s', skill_file, e)
                        continue
                    except Exception as e:  # noqa: BLE001 — one bad file must not abort the scan
                        logger.warning('[SKILLS] Metrics prune: failed to parse %s: %s', skill_file, e)
                        continue
                    frontmatter = parsed.get('frontmatter', {})
                    dir_name = skill_file.parent.name
                    fm_name = frontmatter.get('name') or dir_name
                    live_set_lower.add(str(fm_name).lower())
                    live_set_lower.add(dir_name.lower())
            except OSError as e:
                logger.warning('[SKILLS] Metrics prune aborted — scan error on %s: %s', root, e)
                return

        # Steps 2-3: determine stale keys + delete. The compute AND the deletion must both
        # run under _metrics_lock (nested inside _write_lock, preserving the established
        # _write_lock -> _metrics_lock order): other methods mutate _metrics under
        # _metrics_lock only, so iterating self._metrics.keys() without it risks a
        # "dictionary changed size during iteration" RuntimeError in production.
        stale_keys = []
        with self._write_lock:
            with self._metrics_lock:
                stale_keys = [k for k in self._metrics.keys() if str(k).lower() not in live_set_lower]
                for key in stale_keys:
                    del self._metrics[key]
                    logger.info("[SKILLS] Pruned stale metrics for skill '%s'", key)
                # BUG_0312: a pruned skill leaves no per-skill record, so record the deletion
                # count in the durable global counter (under _metrics_lock, same leaf).
                if stale_keys:
                    self._pruned_total += len(stale_keys)

        # Step 4: flush only if something was removed.
        if stale_keys:
            self._flush_metrics_to_disk()

    # ── Skill Invalidation (status toggle + schema 1.3 migration) ───────────

    def _servable_skill_names(self) -> set:
        """Return the names of skills at a servable one-level location on disk.

        Mirrors ``discover()``'s scan depth (one level deep per root:
        ``<root>/<subdir>/SKILL.md``) but WITHOUT the ``_disabled_names`` filter —
        these are the names that *could* be served if not disabled. Skills only
        reachable deeper (e.g. under an ``INACTIVE/`` subfolder) are NOT included.

        Used by the status toggles (existence validation) and the schema 1.3
        migration (status default: servable → active, non-servable → inactive).
        """
        names = set()
        for root in self._skill_paths:
            if not root.exists():
                continue
            try:
                for skill_dir in root.iterdir():
                    if not skill_dir.is_dir():
                        continue
                    skill_file = skill_dir / 'SKILL.md'
                    if not skill_file.exists():
                        continue
                    try:
                        parsed = parse_skill_file(skill_file)
                    except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                        logger.debug('[SKILLS] Servable-skill scan: skipping unreadable %s: %s', skill_file, e)
                        names.add(skill_dir.name.lower())
                        continue
                    frontmatter = parsed.get('frontmatter', {})
                    name = frontmatter.get('name') or skill_dir.name
                    names.add(str(name).lower())
            except OSError as e:
                logger.warning('[SKILLS] Servable-skill scan error on %s: %s', root, e)
        return names

    def _find_servable_skill_path(self, name: str) -> Optional[Path]:
        """Resolve a skill's SKILL.md path from the servable corpus (index lookup).

        Companion to :meth:`_servable_skill_names` (which returns *names only*): this
        returns the actual ``<root>/<subdir>/SKILL.md`` path for a given name, so a
        registry-absent (soft-evicted) skill can still be loaded on demand. Resolves from
        ``_servable_index`` — built once during ``discover()`` and keyed case-insensitively
        on both the frontmatter ``name`` and the directory name — instead of re-walking the
        disk per call (the old O(|corpus|) parse-per-name walk is gone).

        Only fires for names NOT in the active registry; it does not consult
        ``_disabled_names`` (that is what makes an evicted skill resolvable) and does
        not touch the registry. Returns None when no servable backing file exists, or when
        discovery has not run yet (empty index — see the cold-process guard below).
        """
        # Cold-process guard: mirrors _ensure_discovered's own "no paths configured" guard.
        # Both callers (get_all_metadata re-surface, load_full_instructions soft-eviction)
        # only reach this after discover() has populated the index, so an empty index here
        # means no corpus is configured — return None rather than a stale/empty lookup.
        if not self._skill_paths:
            return None
        hit = self._servable_index.get(str(name).lower())
        return hit[0] if hit else None

    def get_skill_copies(self, name: str) -> List[dict]:
        """Every on-disk copy of ``name`` found by the last ``discover()`` pass.

        Used by scan_skills' live-path/shadow report. The registry and
        ``_servable_index`` each retain only ONE copy per name (the priority winner and
        the first-wins pick respectively), so a lower-priority "shadow" file that shadows
        the live-served copy is invisible to both. This reads the ``_all_skill_paths``
        multi-index — which keeps every copy, including shadowed/disabled ones — and flags
        which entry is actually served.

        Returns a list of dicts, each with:
          ``path``      — ``str`` path to that copy's SKILL.md.
          ``version``   — normalized frontmatter version (``''`` when absent).
          ``tier``      — 'candidate' | 'agent' | 'user' | 'system', derived from the
                          copy's scan root via :func:`_priority_for_root`.
          ``body_hash`` — sha256 (first 10 hex chars) of the parser-normalised ``body``.
                          This is the D-DIFFER predicate: two copies with equal hashes
                          serve byte-identical instructions, so a hash difference means the
                          served content genuinely differs (a version string can lie).
          ``is_live``   — True for the copy the registry actually serves, resolved against
                          the registry winner (NOT the first-wins servable index, whose pick
                          can differ); False otherwise.

        Zero extra I/O: reads only the already-built multi-index; each ``parsed`` dict was
        produced during discovery, so the body hash is computed from cached data. Returns
        an empty list when the name has no on-disk copy (or discovery has not run).
        """
        lower = str(name).lower()
        # Shared-state reads (multi-index + registry winner) under _write_lock so they are
        # atomic against a concurrent discover() swap; hashing runs outside the lock on the
        # snapshot taken here (the multi-index entry itself is stable once swapped in).
        with self._write_lock:
            snapshot = list(self._all_skill_paths.get(lower, []))
            winner = self._skills_registry.get(name)
            if winner is None:  # case-insensitive fallback, mirroring _preview_skill
                for entry in self._skills_registry.values():
                    if str(entry.get('name', '')).lower() == lower:
                        winner = entry
                        break
            live_path = str(winner['file_path']) if winner else None

        copies = []
        for skill_file, parsed in snapshot:
            # Tier from the copy's root: in discover() skill_file == <root>/<dir>/SKILL.md,
            # so skill_file.parent.parent == root and reproduces that pass's root_priority.
            tier = _TIER_LABELS.get(_priority_for_root(skill_file.parent.parent), 'system')
            body_hash = hashlib.sha256((parsed.get('body') or '').encode('utf-8')).hexdigest()[:10]
            copies.append({
                'path': str(skill_file),
                'version': parsed.get('version', ''),
                'tier': tier,
                'body_hash': body_hash,
                'is_live': bool(live_path) and str(skill_file) == live_path,
            })
        return copies

    def _migrate_metrics_to_v13(self) -> None:
        """One-time port of the metrics store from schema 1.2 to 1.3 (idempotent).

        Adds ``status`` (active|inactive) and ``last_used`` (ISO-8601 UTC) per skill,
        creating fresh records for on-disk skills that have no entry yet. Only fills
        *missing* fields — never overwrites an existing status or non-null last_used —
        so a second run is a no-op. Best-effort: callers wrap in try/except; the store
        stays usable (read-side defaults) even if this fails.

        MUST run post-discover (registry + ``_skill_paths`` populated) and prunes
        orphans first so every remaining entry has a backing file somewhere on disk.
        """
        # 1. Prune orphans first (best-effort): afterwards every metrics entry has a
        #    backing file somewhere (served, disabled, INACTIVE/, or candidate).
        try:
            self.prune_stale_metrics()
        except Exception as e:  # noqa: BLE001 — proceed with the current entries on failure
            logger.warning('[SKILLS] Metrics migration prune failed (non-critical): %s', e)

        # 2. Servable set (one-level, no disabled filter) + registry snapshot under lock.
        servable = self._servable_skill_names()
        with self._write_lock:
            registry_paths = {str(name): str(data.get('file_path') or '')
                              for name, data in self._skills_registry.items()}

        # 3. mtime seeds (I/O outside locks): SKILL.md mtime of the servable/registry file
        #    (D-B — no history artifacts exist; schema 1.2 stored no load timestamps).
        seed_last_used: Dict[str, str] = {}
        for name in set(servable) | {str(n).lower() for n in registry_paths}:
            path_str = registry_paths.get(name) or ''
            if not path_str:
                continue
            try:
                mtime = Path(path_str).stat().st_mtime
            except OSError:
                continue
            seed_last_used[name] = _iso_utc(mtime)

        # 4. Apply under the established lock order (_write_lock -> _metrics_lock).
        with self._write_lock:
            with self._metrics_lock:
                for name, entry in list(self._metrics.items()):
                    if not isinstance(entry, dict):
                        continue
                    key = str(name).lower()
                    # Status default (D-A): servable location → active; backing file only
                    # reachable deeper (e.g. INACTIVE/) → inactive (manually retired).
                    if 'status' not in entry:
                        entry['status'] = 'active' if key in servable else 'inactive'
                    # last_used seed: fill missing/null only, never overwrite a real value.
                    if entry.get('last_used') is None and key in seed_last_used:
                        entry['last_used'] = seed_last_used[key]
                    # D-SEED (rollout safety): stamp every pre-existing skill's activity clock to
                    # the current global counter so nothing mass-evicts immediately after ship —
                    # each gets a fresh fair window. Fills missing/None only (idempotent, like the
                    # status/last_used seeds above); never overwrites a real last_activity_turn.
                    if entry.get('last_activity_turn') is None:
                        entry['last_activity_turn'] = self._global_activity_turns
                # Fresh records for on-disk servable skills with no metrics entry yet.
                for name in sorted(servable):
                    if name not in self._metrics:
                        self._metrics[name] = {
                            'total_loads': 0,
                            'by_version': {},
                            'status': 'active',
                            'last_used': seed_last_used.get(name),
                            # Freshly-seeded record gets a fresh activity window (D-SEED).
                            'last_activity_turn': self._global_activity_turns,
                        }
                # Invariant (D-E): every status=inactive entry must be excluded from
                # discovery this process — sync _disabled_names with the final state.
                # NOTE: this mutation does NOT call invalidate_cache(). That is safe
                # because _servable_index is a superset of every on-disk skill (built
                # during discover() before the disabled filter), and compute_scan_signature
                # already folds _disabled_names into the signature — so any later persisted
                # status flip forces a rebuild. Only a pure in-memory add relies on index
                # liveness, which get_all_metadata handles by reading live _disabled_names.
                for name, entry in self._metrics.items():
                    if isinstance(entry, dict) and entry.get('status') == 'inactive':
                        self._disabled_names.add(str(name).lower())

        # 5. Flush once (writes schema 1.3).
        self._flush_metrics_to_disk()

    def _apply_status_flip(self, name: str, new_status: str) -> Tuple[bool, str]:
        """Shared core for ``disable_skill``/``enable_skill``: flip one skill's status.

        Validates the name (registry, servable backing file, or metrics entry), mutates
        ``_disabled_names`` + the metrics ``status`` under nested locks
        (_write_lock -> _metrics_lock), then persists + invalidates the discovery cache
        OUTSIDE the write lock (mirrors prune_stale_metrics) so the very next scan
        excludes/includes the skill.
        """
        if not isinstance(name, str) or not name.strip():
            return False, "skill 'name' is required"
        key = name.lower()

        # Validate: served (registry), servable on disk, or has a metrics entry.
        with self._write_lock:
            in_registry = any(n.lower() == key for n in self._skills_registry)
        with self._metrics_lock:
            has_metrics = any(n.lower() == key for n in self._metrics)
        if not (in_registry or has_metrics or key in self._servable_skill_names()):
            return False, f"skill '{name}' not found"

        # Mutate under nested locks (established order; never reversed).
        with self._write_lock:
            if new_status == 'inactive':
                self._disabled_names.add(key)
            else:
                self._disabled_names.discard(key)

            with self._metrics_lock:
                entry = self._metrics.setdefault(name, _default_metrics_entry('active'))
                if not isinstance(entry, dict):
                    entry = _default_metrics_entry(new_status)
                    self._metrics[name] = entry
                entry['status'] = new_status
                # provenance: this flip path is the operator/UI toggle, so a disable records
                # manual_disabled (the cache never auto-revives such a skill); an enable clears
                # any prior reason. Automatic retirements set their own reason at their site.
                entry['inactive_reason'] = REASON_MANUAL if new_status == 'inactive' else None
                # BUG_0312 churn: a disable/enable is a lifecycle transition.
                entry['transitions'] = entry.get('transitions', 0) + 1

        # Persist + invalidate OUTSIDE the write lock (flush takes _metrics_lock itself).
        self._flush_metrics_to_disk()
        self.invalidate_cache()  # CRITICAL — else discovery won't re-scan until TTL expiry
        return True, f"skill '{name}' is now {new_status}"

    def disable_skill(self, name: str) -> Tuple[bool, str]:
        """Soft-retire a skill (reversible): mark it inactive and stop serving it.

        Returns ``(ok, message)``. The skill's metrics are kept (status=inactive) so it
        can be re-enabled later; discovery, registration, scan_skills and the advisor all
        honor ``_disabled_names``, so no downstream changes are needed.
        """
        return self._apply_status_flip(name, 'inactive')

    def enable_skill(self, name: str) -> Tuple[bool, str]:
        """Re-activate a previously disabled skill. Returns ``(ok, message)``."""
        return self._apply_status_flip(name, 'active')

    def get_inactive_names(self) -> set:
        """Lowercase names of skills persisted as status=inactive (schema 1.3)."""
        with self._metrics_lock:
            return {str(name).lower() for name, m in self._metrics.items()
                    if isinstance(m, dict) and m.get('status') == 'inactive'}

    def is_skill_disabled(self, name: str) -> bool:
        """Return True if the skill (by any casing) is currently disabled/inactive.

        Public accessor for ``_disabled_names`` so tools (e.g. ``load_skill``) can check a
        skill's enabled state without reaching into a private field.
        """
        return str(name).lower() in self._disabled_names

    def list_skills_with_status(self) -> List[Dict[str, Any]]:
        """Union of registry skills + inactive metrics entries, with status fields.

        For the API list endpoint: each entry is ``{name, status, active, total_loads,
        rating_avg}``. Registry read under _write_lock, then metrics under _metrics_lock
        (established order; never reversed).
        """
        with self._write_lock:
            registry_names = {str(n) for n in self._skills_registry}
        with self._metrics_lock:
            metrics_snap = _copy.deepcopy(self._metrics)

        all_names = set(registry_names)
        for name, m in metrics_snap.items():
            if isinstance(m, dict) and m.get('status') == 'inactive':
                all_names.add(str(name))

        result: List[Dict[str, Any]] = []
        for name in sorted(all_names):
            entry = metrics_snap.get(name) or {}
            status = entry.get('status', 'active') if isinstance(entry, dict) else 'active'
            ratings = (entry.get('ratings') or {}) if isinstance(entry, dict) else {}
            rating_avg = round(ratings['sum'] / ratings['count'], 2) if ratings.get('count') else None
            # Exact-case key: metrics keys are the frontmatter/dir names as discovered.
            exact_key = next((k for k in metrics_snap if str(k).lower() == name.lower()), None)
            entry = metrics_snap.get(exact_key, {}) if exact_key is not None else {}
            result.append({
                'name': name,
                'status': status,
                'active': status != 'inactive',
                'total_loads': int(entry.get('total_loads', 0)) if isinstance(entry, dict) else 0,
                'rating_avg': rating_avg,
            })
        return result

    def _rank_key(self, entry: Dict[str, Any], name: str) -> Tuple:
        """Composite rank key for the count-cap rebalance pass (ascending = worst-first).

        Order of preference: rating average (desc), total loads (desc), last-used ISO
        timestamp (desc), then name (asc) as a final tiebreak so the order is fully
        deterministic. An unrated skill (no ratings recorded) sorts below any rated one
        because its rating component is ``-1.0`` (below the 0..10 rating range). A missing
        ``last_used`` becomes ``''`` which sorts first = oldest/unknown.
        """
        r = (entry.get('ratings') or {}) if isinstance(entry, dict) else {}
        n = r.get('count', 0)
        avg = (r['sum'] / n) if n else None
        rating_num = avg if avg is not None else -1.0
        loads = entry.get('total_loads', 0) if isinstance(entry, dict) else 0
        last_used = (entry.get('last_used') or '') if isinstance(entry, dict) else ''
        return (rating_num, loads, last_used, str(name).lower())

    def _always_protected_set(self) -> frozenset:
        """Resolve the always-protected (unremovable) meta-skill set as a lowercase name set.

        Reads ``skill_always_protected`` from the pool's llm_cfg when available (set by the config
        handler / persistence restore, already normalized to the canonical lowercase comma-separated
        string via ``format_skill_always_protected``); otherwise parses the raw string defensively.
        Falls back to the DEFAULT four meta-skills on any missing/blank value so they are always
        protected. Case-insensitive on both sides by construction.
        """
        pool = getattr(self, 'pool', None)
        cfg = getattr(pool, 'llm_cfg', None) if pool is not None else None
        val = cfg.get('skill_always_protected') if isinstance(cfg, dict) else None
        if val is None:
            return parse_skill_always_protected(SKILL_ALWAYS_PROTECTED_DEFAULT)
        return parse_skill_always_protected(val)

    def _classify_active(self, metrics_snap: Dict[str, Any], active_names: List[str],
                         global_turns_snap: int, now: float,
                         score_kw: Dict[str, Any],
                         always_protected: Optional[frozenset] = None) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
        """One read-only pass over the snapshot classifying every ACTIVE skill (plan §4.3).

        Pure over the already-deepcopied snapshot — no locks re-acquired per skill
        (``_activity_age`` is lock-free; it reads only its args). Returns ``(info, counts)`` where
        ``info[nm] = {'class', 'score'}`` and ``counts`` tallies each class. Shared by the real
        pass and the read-only preview so their per-skill numbers can never drift.
        """
        info: Dict[str, Dict[str, Any]] = {}
        counts: Dict[str, int] = {CLASS_BAD: 0, CLASS_PROTECTED: 0, CLASS_USEFUL: 0,
                                  CLASS_USELESS: 0, CLASS_UNPROVEN: 0}
        for nm in active_names:
            m = metrics_snap.get(nm) or {}
            r_ = (m.get('ratings') or {}) if isinstance(m, dict) else {}
            raw_n = r_.get('count', 0)
            avg = (r_['sum'] / raw_n) if raw_n else None
            # BUG_0711 (Option A′): feed an EFFECTIVE count into the pure scoring functions —
            # distinct raters when the flag is on and rater data is present, else the raw
            # rating count (byte-identical legacy behavior). This is the anti-inflation lever:
            # one lineage-rooted rater (e.g. an orchestrator's whole child fan-out) can never
            # satisfy n_min on its own. ``avg`` stays the true average over ALL ratings.
            n = _effective_rater_count(r_, flag_enabled=_ac_settings.SKILL_DISTINCT_RATER)
            L = m.get('total_loads', 0) if isinstance(m, dict) else 0
            A = self._activity_age(m, global_turns_snap, now)
            hints_n = int((m.get('hints', 0) or 0) if isinstance(m, dict) else 0)
            asl_n = int((m.get('agent_selected_loads', 0) or 0) if isinstance(m, dict) else 0)
            cls = skill_classify(n, avg, A, **score_kw['classify'],
                                 hints=hints_n, agent_selected_loads=asl_n,
                                 hint_useless_min=SKILL_HINT_USELESS_MIN)
            # Always-protected (unremovable) meta-skills are FORCED to PROTECTED here — this single
            # override beats BAD (which normally wins the §7 precedence) and everything else. Because
            # both the real pass and the read-only preview build their eviction candidate set from
            # ``class != CLASS_PROTECTED``, a forced-PROTECTED skill is unreachable by EITHER gate
            # (absolute OR count-cap). The score stays as computed (only used for within-class
            # ordering; PROTECTED is excluded from eviction anyway). Case-insensitive on both sides.
            if always_protected is not None and str(nm).lower() in always_protected:
                cls = CLASS_PROTECTED
            sc = skill_score(n, avg, L, A, **score_kw['score'])['score']
            info[nm] = {'class': cls, 'score': sc}
            counts[cls] = counts.get(cls, 0) + 1
        return info, counts

    @staticmethod
    def _scoring_kwargs(q0: float = None, kq: int = None, n_half: float = None, g_half: float = None,
                        r_floor: float = None, tau_turns: int = None, dq: float = None,
                        n_min: int = None, fair_window_turns: int = None) -> Dict[str, Any]:
        """Resolve scoring constants (None → research defaults). Shared by pass + preview so the
        two read the SAME values — the "preview always matches a real pass" guarantee."""
        d = _SKILL_SCORE_DEFAULTS
        return {
            'score': {'q0': q0 if q0 is not None else d['q0'],
                      'kq': kq if kq is not None else d['kq'],
                      'n_half': n_half if n_half is not None else d['n_half'],
                      'g_half': g_half if g_half is not None else d['g_half'],
                      'r_floor': r_floor if r_floor is not None else d['r_floor'],
                      'tau_turns': tau_turns if tau_turns is not None else d['tau_turns']},
            'classify': {'q0': q0 if q0 is not None else d['q0'],
                         'kq': kq if kq is not None else d['kq'],
                         'dq': dq if dq is not None else d['dq'],
                         'n_min': n_min if n_min is not None else d['n_min'],
                         'fair_window_turns': fair_window_turns if fair_window_turns is not None
                         else d['fair_window_turns']},
        }

    def _serve_candidate_names(self, metrics_snap, servable, env_disabled, active_names=None):
        """Serve-candidate set = active ∪ (servable inactive not env-disabled), from a metrics snapshot.

        ``active_names`` may be passed when the caller already computed the active list (avoids a
        second scan); when None it is derived from ``metrics_snap``. The inactive-servable tail is
        the comprehension both call sites (the pre-loop pin and the per-iteration re-read) used
        inline before this extraction, so they now share one definition (no drift)."""
        if active_names is None:
            active_names = [nm for nm, m in metrics_snap.items()
                            if isinstance(m, dict) and m.get('status') == 'active']
        inactive = [nm for nm, m in metrics_snap.items()
                    if isinstance(m, dict) and m.get('status') == 'inactive'
                    and str(nm).lower() in servable and str(nm).lower() not in env_disabled]
        return list(active_names) + inactive

    def _fresh_class_counts(self):
        """Fresh zeroed class-count tally (backs the active-row table + existing tests)."""
        return {cls: 0 for cls in (CLASS_BAD, CLASS_PROTECTED, CLASS_USEFUL,
                                   CLASS_USELESS, CLASS_UNPROVEN)}

    def rebalance_active_skills(self, k: float = SKILL_ACTIVE_TARGET_K,
                                min_cap: int = SKILL_ACTIVE_MIN_CAP,
                                max_cap: int = SKILL_ACTIVE_MAX_CAP,
                                q0: float = None, kq: int = None, n_half: float = None,
                                g_half: float = None, r_floor: float = None, tau_turns: int = None,
                                dq: float = None, n_min: int = None, fair_window_turns: int = None,
                                max_evictions_per_pass: int = _SKILL_MAX_EVICTIONS_PER_PASS_DEFAULT,
                                stop_event: Optional['threading.Event'] = None) -> dict:
        """One-shot adaptive rebalance pass (plan §7 + Phase C OR-composition). Best-effort; never raises.

        ``stop_event`` (optional): a caller-supplied threading.Event — pool/core.py passes one so
        shutdown() can interrupt the one-shot at a safe boundary (before/after any apply or the
        potentially blocking registry refresh) and make its join(2.0) succeed. A live, never-returning
        thread is a process-level GC root that permanently pins its bound AgentPool, so an interruptible
        target is required. When None (all other callers, incl. compute_rebalance_preview) behavior is
        byte-identical to before.

        ``n_valuable`` is counted over the SERVE-CANDIDATE set (active ∪ servable, non-env-disabled
        inactive) so deactivating a skill cannot ratchet the desired count down. The desired count is
        now VALUE-driven (BUG_0314): ``raw = round(k × n_valuable)``, where ``n_valuable`` is the count
        of servable skills whose class is PROTECTED or USEFUL (``_VALUE_CLASSES``). ``n_qualified`` (the
        old touched count) is still reported for the UI table but no longer drives the cap. Two
        independent bounds are applied:

        - **Eviction** is floored at ``min_cap`` — it is a LOWER BOUND ON EVICTION, never a
          force-enable mandate. We evict lowest-ranked active skills only down to
          ``evict_threshold = max(min_cap, min(max_cap, raw))``; a tiny corpus can therefore sit
          far below min_cap without being pruned.
        - **Re-enable** is bounded by the actual servable corpus — we raise the active count back
          toward ``raw`` but never beyond ``reenable_target = min(max_cap, raw, n_servable)``, so a
          small corpus is never pushed to enable up to min_cap/max_cap.

        Phase C (research §9/§17): eviction is **OR-composed** — a skill is evicted if the cap
        budget selects it OR its class is BAD / USELESS-past-window (the absolute gate; fixes the
        K=1.0 "nothing ever evicted" gap). PROTECTED skills are EXCLUDED from the candidate set
        entirely (immune to both gates while A < fair_window_turns). The final list is ordered by
        ``eviction_rank_key`` so BAD evicts before USELESS, and bounded by
        ``max_evictions_per_pass`` (D-SAFE) so a bad config cannot nuke the corpus.

        D-A: non-servable-location skills count toward N_qualified but are never auto-re-enabled
        (they need a file move, not a status flip). Runs in a background thread at startup
        (post-discover). Returns a summary dict for logging; any internal exception is caught and
        logged so it can never break startup.

        Phase C note: the absolute gate (BAD/USELESS-past-window) is NOT independently toggleable
        from inside the manager — the master switch ``skill_auto_invalidate_enabled`` gates the
        whole pass at the pool level (pool/core.py). Setting ``max_evictions_per_pass=0`` disables
        BOTH gates (cap-only-off = full no-op; see plan §7 rollback table).

        OD-1 (BUG_0314 follow-up): the evict+apply is now a BOUNDED CONVERGENCE LOOP rather than a
        single pass, so one boot reaches the value-driven target instead of ~``ceil((A-target)/max_ev)``
        restarts. The STABLE target quantities (``raw``/``evict_threshold``/``reenable_target``/
        ``n_valuable``/``n_servable``/``max_ev``) are computed ONCE before the loop — they do not move as
        non-valuable actives are retired (no-ratchet, Q4). Each iteration re-reads the fresh active set
        from ``_metrics`` (reflecting prior applies), re-classifies, recomputes the per-iteration
        ``to_evict`` (still D-SAFE-bounded by ``max_ev``) and ``to_reenable``, then applies. It stops on:
        convergence (active reached the ``evict_threshold`` floor), no-progress (an iteration that both
        evicts and re-enables nothing), or the iteration cap
        (``ceil(max(0, active_before - evict_threshold) / max_ev) + 1`` clamped to ``[1, 12]``) — a
        pathological tiny ``max_ev`` can never spin. The FINAL state matches the old single pass exactly;
        near-target/healthy pools (the common case) exit in one iteration (max_ev=0 with a positive
        re-enable budget takes 2 iterations but the final state is unchanged). The whole loop stays
        best-effort under the
        existing ``try/except``: an exception in any iteration is logged and the summary returns with
        whatever was applied so far.
        """
        summary = {'evicted': [], 'reenabled': [], 'n_qualified': 0, 'n_valuable': 0, 'target': 0,
                   'active_before': 0, 'iterations': 0}
        # Cooperative stop (pool/core.py passes this Event): if teardown already signalled a stop,
        # return immediately so the one-shot never does work the pool is about to discard. This is
        # the primary interrupt point — a thread that never returns pins its bound pool forever.
        if stop_event is not None and stop_event.is_set():
            logger.debug('[SKILLS] Rebalance skipped at entry (stop_event already set)')
            return summary
        try:
            # (0) one-time porting + orphan cleanup (post-discover; registry/_skill_paths ready).
            self._migrate_metrics_to_v13()

            # (a) READ-ONLY SNAPSHOT before any mutation (stability guarantee, Q5). The durable
            # activity counter is captured in the SAME lock block — one pass, no re-acquire.
            with self._metrics_lock:
                metrics_snap = _copy.deepcopy(self._metrics)
                global_turns_snap = self._global_activity_turns
            servable = self._servable_skill_names()  # one-level walk (I/O, outside locks)
            n_servable = len(servable)               # hard ceiling on what can be active
            env_disabled = set(SKILLS_DISABLED)      # never auto-re-enable these

            # "Active" is derived from the durable metrics status, NOT the live registry:
            # disable/enable flips mutate _disabled_names and invalidate the discovery cache
            # (which removes disabled skills from the registry), so the registry would under-
            # count active skills after any flip. Metrics status is stable across a pass.
            active_before = sum(1 for m in metrics_snap.values()
                                if isinstance(m, dict) and m.get('status') == 'active')

            # (b-pre) Phase C: resolve scoring constants + classify the SERVE-CANDIDATE set ONCE to pin
            # the STABLE target quantities used by every loop iteration. PROTECTED (fair window open)
            # skills are excluded from the eviction candidate set and the value target sees identical
            # per-skill classes. BUG_0314 §3 widens the classify input to active ∪ servable-inactive so
            # an evicted-but-still-valuable skill keeps counting toward n_valuable (no-ratchet, Q4) —
            # which is exactly why n_valuable (and therefore raw/evict_threshold/reenable_target) is
            # STABLE across iterations: retiring non-valuable actives never changes the serve-set tally.
            score_kw = self._scoring_kwargs(q0=q0, kq=kq, n_half=n_half, g_half=g_half, r_floor=r_floor,
                                            tau_turns=tau_turns, dq=dq, n_min=n_min,
                                            fair_window_turns=fair_window_turns)
            now = time.time()
            always_protected = self._always_protected_set()
            serve_names = self._serve_candidate_names(metrics_snap, servable, env_disabled)
            info, _ = self._classify_active(metrics_snap, serve_names, global_turns_snap, now, score_kw,
                                            always_protected=always_protected)

            # (b) informational touched-count over the FULL corpus (kept for the UI table; no longer
            # drives the cap). Status flips never touch loads/ratings, so this is stable across iters.
            n_qualified = sum(
                1 for m in metrics_snap.values()
                if isinstance(m, dict) and (
                    m.get('total_loads', 0) >= 1 or (m.get('ratings') or {}).get('count', 0) >= 1))
            # BUG_0314: the VALUE target replaces the touched target. n_valuable counts servable
            # VALUABLE skills (PROTECTED ∪ USEFUL) across serve_names; k (default 1.0) is an optional
            # multiplier retained for continuity (OD-2). Counted over the union → deactivating a skill
            # does not lower the target (Q4 no-ratchet). Stable across the convergence loop (see above).
            n_valuable = sum(1 for nm in serve_names if info[nm]['class'] in _VALUE_CLASSES)
            raw = round(k * n_valuable)

            # min_cap is a LOWER BOUND ON EVICTION, not a force-enable floor: we never evict
            # active skills below min_cap regardless of how low `raw` goes. The eviction
            # threshold is therefore clamped to [min_cap, max_cap]. (A tiny corpus can thus
            # legitimately sit far below min_cap — min_cap only stops us from pruning it.)
            evict_threshold = max(min_cap, min(max_cap, raw))

            # Re-enable is bounded by the ACTUAL servable corpus so a small corpus is never
            # pushed to enable up to min_cap/max_cap: we only ever raise the active count back
            # toward `raw`, and never beyond what can actually be served.
            reenable_target = min(max_cap, raw, n_servable)

            # (b'') D-SAFE: never evict more than max_evictions_per_pass in one ITERATION — the top-N by
            # rank key survive a bad config. Clamped to [0, 1000] like the Phase E config handler. Stable
            # across the convergence loop (it is a config input, not derived from the active set).
            try:
                max_ev = int(max_evictions_per_pass)
            except (TypeError, ValueError):
                max_ev = _SKILL_MAX_EVICTIONS_PER_PASS_DEFAULT
            max_ev = min(max(0, max_ev), 1000)

            # OD-1 iteration cap (D-SAFE convergence guarantee): ceil(shortfall / per-iter max) + 1 slack
            # step for the final re-enable/no-op check, clamped to [1, 12]. A default max_ev=25 reaching a
            # 150-shortfall target needs ceil(150/25)+1 = 7; a pathological tiny max_ev can never spin.
            _shortfall = max(0, active_before - evict_threshold)
            max_iterations = max(1, min(12, -(-_shortfall // max(1, max_ev)) + 1))

            # Aggregators across ALL iterations (union, ordered within each iteration's pass).
            all_evicted = []
            all_reenabled = []
            all_abs_gate = []
            all_cap_only = []
            abs_gate_set = set()
            class_counts = self._fresh_class_counts()
            iterations = 0
            final_active = active_before
            info_last = info  # last iteration's fresh classification (for the audit log below)

            # When the task-aware skill cache is on, cache_evict_tick owns eviction/sizing, so the
            # legacy rebalance absolute-gate + cap-draw must NOT run in parallel and one-way-ratchet
            # USELESS/UNPROVEN away (the cache's prefetch veto handles BAD; USELESS/UNPROVEN are not
            # auto-evictors under cache mode). Captured once here; False (inert) when the cache is
            # OFF → the OFF path below is byte-identical. Re-enable stays rebalance's responsibility.
            cache_owns_eviction = self._cache_enabled()

            for iteration in range(1, max_iterations + 1):
                # Cooperative stop: exit before doing more apply/flush work this iteration. The
                # pre-refresh guard below then skips the (potentially blocking) registry scan so
                # an interrupted one-shot returns promptly instead of stalling teardown's join.
                if stop_event is not None and stop_event.is_set():
                    logger.debug('[SKILLS] Rebalance stopped early before iteration %d', iteration)
                    break
                iterations = iteration

                # (a-iter) Re-read the FRESH active set + classify so this iteration sees the state the
                # previous iteration(s) applied. serve_names is status-invariant (active ∪ servable-
                # inactive), so the value tally is unchanged — only which names are ACTIVE moved.
                with self._metrics_lock:
                    metrics_snap = _copy.deepcopy(self._metrics)
                    global_turns_snap = self._global_activity_turns
                active_names = [nm for nm, m in metrics_snap.items()
                                if isinstance(m, dict) and m.get('status') == 'active']
                active_now = len(active_names)
                serve_names = self._serve_candidate_names(metrics_snap, servable, env_disabled,
                                                         active_names=active_names)
                info, _ = self._classify_active(metrics_snap, serve_names, global_turns_snap, now, score_kw,
                                                always_protected=always_protected)
                info_last = info
                # class_counts keeps its ACTIVE-ONLY contract (it backs the active-row table + existing
                # tests); the servable-wide value tally is n_valuable (computed once, stable) — never merged.
                class_counts = self._fresh_class_counts()
                for nm in active_names:
                    class_counts[info[nm]['class']] += 1

                # PROTECTED is immune to ALL eviction — excluded from the candidate set entirely (§9/§17).
                candidates = [nm for nm in active_names if info[nm]['class'] != CLASS_PROTECTED]

                # (b') OR-composition: absolute gate ∪ cap budget, ordered by eviction_rank_key so
                # BAD(0) < USELESS(1) < UNPROVEN(2) < USEFUL(3) evicts first (research §17). Recomputed
                # from the FRESH active set each iteration (the budget shrinks as junk is retired).
                abs_evict = {nm for nm in candidates if info[nm]['class'] in _ABSOLUTE_GATE_CLASSES}
                # Cap budget, BUG_0314 §3b (OD-6): the eviction budget now counts NON-VALUABLE actives so
                # we never leave junk occupying slots while valuable inactive skills go orphaned (the
                # residue that made the next pass a permanent no-op). Bounds [min_cap, max_cap]:
                #   - never evict below min_cap (the floor),
                #   - never retire more junk than actually exists (clamp to the junk count),
                #   - but always honor the hard max_cap ceiling when active_now > max_cap.
                non_valuable_cands = [nm for nm in candidates if info[nm]['class'] not in _VALUE_CLASSES]
                cap_target = max(active_now - max_cap,                    # honor the hard ceiling
                                 min(len(non_valuable_cands),              # retire the junk
                                     max(0, active_now - min_cap)))        # never below the floor
                ordered_cands = sorted(candidates,
                                       key=lambda nm: eviction_rank_key(info[nm]['class'], info[nm]['score'], nm))
                cap_evict = set(ordered_cands[:cap_target])  # cap draws worst-first from candidates

                # D-SAFE: truncate this iteration's eviction union to max_ev.
                to_evict_list = sorted(abs_evict | cap_evict,
                                       key=lambda nm: eviction_rank_key(info[nm]['class'], info[nm]['score'], nm))
                to_evict_list = to_evict_list[:max_ev]
                if cache_owns_eviction:
                    # cache_evict_tick owns eviction: drop this pass's eviction union (both the
                    # applied SET and the reported LIST, so nothing is applied and nothing is
                    # reported). Re-enable below still runs. Inert when the cache is OFF.
                    to_evict_list = []
                to_evict = set(to_evict_list)

                # Re-enable ranking stays on the legacy _rank_key, but BUG_0314 §3 item 4 restricts the
                # candidate pool to VALUABLE inactive skills so a pass never refills slots with the low-value
                # skills it just evicted. The lookup is GUARDED (info.get(...)): any name outside
                # serve_names must not raise KeyError, which the blanket except below would swallow into a
                # silent no-op that still returns a plausible-looking dict.
                # When the cache is on, never refill a slot with a skill an operator disabled
                # (manual_disabled) — that would override operator intent. No-op when off.
                _skip_manual = self._cache_enabled()
                inactive_cands = [nm for nm, m in metrics_snap.items()
                                  if isinstance(m, dict) and m.get('status') == 'inactive'
                                  and str(nm).lower() in servable and str(nm).lower() not in env_disabled
                                  and not (_skip_manual
                                           and m.get('inactive_reason') == REASON_MANUAL)]
                valuable_inactive = [nm for nm in inactive_cands
                                     if info.get(nm, {}).get('class') in _VALUE_CLASSES]
                inactive_ranked = sorted(valuable_inactive,
                                         key=lambda nm: self._rank_key(metrics_snap[nm], nm), reverse=True)

                # §3b (OD-6): the re-enable budget is measured against VALUABLE actives that SURVIVED the
                # eviction, not total survivors, so the slots freed by evicted junk are refilled with
                # valuable inactive skills (closing the residue gap) instead of left to drift.
                # When the task-aware skill cache owns eviction, honor its target size so boot
                # rebalance does not re-enable dozens of cache-evicted skills above target.
                valuable_active_after = sum(1 for nm in active_names
                                            if nm not in to_evict and info[nm]['class'] in _VALUE_CLASSES)
                if cache_owns_eviction:
                    cache_cap = min(reenable_target, self._cache_target())
                    reenable_budget = max(0, cache_cap - active_now)
                else:
                    reenable_budget = max(0, reenable_target - valuable_active_after)
                to_reenable = inactive_ranked[:reenable_budget]

                # (d) NO-PROGRESS break: nothing to evict AND nothing to re-enable → the pool is settled
                # (this is the single-iteration exit for healthy / tiny / max_ev=0 / at-target pools).
                if not to_evict and not to_reenable:
                    final_active = active_now
                    break

                # (d) APPLY this iteration in bulk under nested locks, then ONE flush + ONE invalidate +
                # ONE re-scan (D-F) so the NEXT iteration's snapshot reflects this iteration's mutations.
                with self._write_lock:
                    for nm in to_evict:
                        self._disabled_names.add(str(nm).lower())
                    for nm in to_reenable:
                        self._disabled_names.discard(str(nm).lower())
                    with self._metrics_lock:
                        for nm in to_evict:
                            self._metrics.setdefault(nm, _default_metrics_entry('active'))['status'] = 'inactive'
                        for nm in to_reenable:
                            ent = self._metrics.setdefault(nm, _default_metrics_entry('active'))
                            ent['status'] = 'active'
                            ent['inactive_reason'] = None
                            if ent.get('origin') == ORIGIN_PROBATION:
                                ent['origin'] = ORIGIN_DEMAND
                                ent['prefetched_turn'] = None
                self._flush_metrics_to_disk()
                # Registry refresh (invalidate_cache + _ensure_discovered) is DEFERRED to a single
                # post-loop call below: the convergence loop reads _metrics + the pre-captured
                # servable set directly each iteration (never the registry), so a per-iteration
                # re-scan (~1.2s I/O, up to 12x) is redundant I/O (ties into BUG_0310 boot speed).

                # Aggregate this iteration into the union totals (preserving per-pass ordering).
                all_evicted.extend(to_evict_list)
                all_reenabled.extend(to_reenable)
                this_abs = [nm for nm in to_evict_list if nm in abs_evict]
                all_abs_gate.extend(this_abs)
                all_cap_only.extend([nm for nm in to_evict_list if nm not in abs_evict])
                abs_gate_set.update(this_abs)
                final_active = active_now - len(to_evict_list) + len(to_reenable)

                logger.debug('[SKILLS] Rebalance iter=%d evicted=%d (abs=%d cap=%d) reenabled=%d '
                             'active_after=%d target=%d',
                             iteration, len(to_evict_list), len(this_abs),
                             len(to_evict_list) - len(this_abs), len(to_reenable), final_active, evict_threshold)

                # (d) CONVERGENCE break: the eviction side has reached the value-driven floor; the
                # per-iteration re-enable keeps it pinned there, so the pool is at the target.
                if final_active <= evict_threshold:
                    break

            # (e) ONE deferred registry refresh for the FINAL state only — the convergence loop
            # read _metrics directly each iteration, so per-iteration rescans were redundant I/O.
            # Skipped when a stop_event was set: this refresh path (invalidate_cache + _ensure_discovered
            # -> discover) is the last place the one-shot can block, so an interrupted teardown must not
            # re-enter it. The metrics mutations applied above are already consistent without it.
            _stopped = stop_event is not None and stop_event.is_set()
            if (all_evicted or all_reenabled) and not _stopped:
                self.invalidate_cache()
                self._ensure_discovered()  # evicted dropped, re-enabled registered (final state only)

            summary.update(n_qualified=n_qualified, n_valuable=n_valuable, raw=raw, evict_threshold=evict_threshold,
                           reenable_target=reenable_target, n_servable=n_servable,
                           target=final_active, active_before=active_before, iterations=iterations,
                           evicted=all_evicted, reenabled=all_reenabled,
                           class_counts=class_counts,
                           evicted_absolute_gate=all_abs_gate,
                           evicted_cap_only=all_cap_only)
            logger.info('[SKILLS] Rebalance: N_qualified=%d n_valuable=%d raw=%d evict_threshold=%d reenable_target=%d '
                        'n_servable=%d active_before=%d active_after=%d evicted=%d (abs=%d cap=%d) '
                        'max_evictions_per_pass=%d reenabled=%d iterations=%d classes=%s',
                        n_qualified, n_valuable, raw, evict_threshold, reenable_target, n_servable,
                        active_before, final_active,
                        len(all_evicted), len(all_abs_gate), len(all_cap_only),
                        max_ev, len(all_reenabled), iterations, class_counts)
            # E2 audit log with class + gate attribution. info_last is the LAST iteration's fresh
            # classification; for a servable skill its class is status-invariant (so correct even if it
            # was evicted in an earlier iteration), and a non-servable skill absent from the final
            # serve-set falls back to '?' via .get().
            for nm in all_evicted:
                src = 'absolute-gate' if nm in abs_gate_set else 'count-cap'
                logger.info("[SKILLS] Auto-inactivated '%s' (%s, %s)", nm, info_last.get(nm, {}).get('class', '?'), src)
            for nm in all_reenabled:
                logger.info("[SKILLS] Auto-activated   '%s' (count-cap)", nm)
        except Exception as e:  # noqa: BLE001 — must NEVER break startup/discovery
            logger.warning('[SKILLS] rebalance_active_skills failed (non-critical): %s', e)
        return summary

    def compute_rebalance_preview(self, k: float = SKILL_ACTIVE_TARGET_K,
                                  min_cap: int = SKILL_ACTIVE_MIN_CAP,
                                  max_cap: int = SKILL_ACTIVE_MAX_CAP,
                                  q0: float = None, kq: int = None, n_half: float = None,
                                  g_half: float = None, r_floor: float = None, tau_turns: int = None,
                                  dq: float = None, n_min: int = None, fair_window_turns: int = None,
                                  max_evictions_per_pass: int = _SKILL_MAX_EVICTIONS_PER_PASS_DEFAULT) -> dict:
        """READ-ONLY preview of what a rebalance pass WOULD compute. Never mutates state.

        Runs the exact same read-only math as the FIRST iteration of :meth:`rebalance_active_skills`
        (deepcopy snapshot + activity-counter capture under ``_metrics_lock`` + one servable walk +
        the pure target math) so the target quantities always match a real pass — but applies
        NOTHING: no migration, no
        ``_disabled_names`` mutation, no metrics flush, no cache invalidation, no re-scan. Safe to
        call at any time and never raises (any internal failure is caught and reported via an
        ``'error'`` key).

        Phase C additions: a per-active-skill breakdown (``skills`` rows with class/score/n/L/A),
        aggregate ``class_counts``, and the projected eviction lists — ``would_evict_absolute_gate``
        (BAD / USELESS-past-window), ``would_evict_cap_only`` (cap budget only) and their union
        ``would_evict`` ordered by ``eviction_rank_key`` and bounded by ``max_evictions_per_pass`` —
        mirroring the real pass's OR-composition. NOTE (OD-1): the real pass now CONVERGES across up
        to 12 bounded iterations, so a shortfall larger than ``max_evictions_per_pass`` will evict
        more than this single-pass projection shows; the projection matches the real pass exactly only
        when the shortfall fits within one ``max_evictions_per_pass`` budget (the near-target case).

        Return keys: ``n_qualified`` (informational), ``n_valuable`` (the value target driver), ``raw``,
        ``evict_threshold``, ``reenable_target``, ``n_servable``, ``active_count``, ``ok`` (plus
        ``k``/``min_cap``/``max_cap`` echoed back for the UI, and ``error`` on failure).
        """
        result = {'ok': False, 'n_qualified': 0, 'n_valuable': 0, 'raw': 0, 'evict_threshold': 0,
                  'reenable_target': 0, 'n_servable': 0, 'active_count': 0,
                  'k': k, 'min_cap': min_cap, 'max_cap': max_cap}
        try:
            # READ-ONLY SNAPSHOT — identical to rebalance_active_skills (a), but we deliberately
            # SKIP _migrate_metrics_to_v13() here: that is a one-time porting step with side
            # effects and would be wrong for a pure preview. The activity counter is captured in
            # the SAME lock block as the snapshot (one pass, no re-acquire).
            with self._metrics_lock:
                metrics_snap = _copy.deepcopy(self._metrics)
                global_turns_snap = self._global_activity_turns
            servable = self._servable_skill_names()  # one-level walk (I/O, outside locks) — keep the SET
            n_servable = len(servable)               # hard ceiling on what can be active
            env_disabled = set(SKILLS_DISABLED)      # never auto-re-enable (mirrors the real pass)

            # "Active" derived from the durable metrics status (same derivation as rebalance).
            active_names = [nm for nm, m in metrics_snap.items()
                            if isinstance(m, dict) and m.get('status') == 'active']
            active_count = len(active_names)

            # Phase C / BUG_0314 §3.5: per-skill class/score via the SAME pure functions + inputs as the
            # real pass (shared _classify_active helper), classified over the SERVE-CANDIDATE set
            # (active ∪ servable-inactive) so n_valuable mirrors the real pass exactly. Still purely
            # over the snapshot (no migration, no mutation).
            score_kw = self._scoring_kwargs(q0=q0, kq=kq, n_half=n_half, g_half=g_half, r_floor=r_floor,
                                            tau_turns=tau_turns, dq=dq, n_min=n_min,
                                            fair_window_turns=fair_window_turns)
            now = time.time()
            always_protected = self._always_protected_set()
            serve_names = list(active_names) + [
                nm for nm, m in metrics_snap.items()
                if isinstance(m, dict) and m.get('status') == 'inactive'
                and str(nm).lower() in servable and str(nm).lower() not in env_disabled]
            info, _ = self._classify_active(metrics_snap, serve_names, global_turns_snap, now, score_kw,
                                            always_protected=always_protected)
            # class_counts stays ACTIVE-ONLY (backs the active-row table); value tally is n_valuable.
            class_counts = {cls: 0 for cls in (CLASS_BAD, CLASS_PROTECTED, CLASS_USEFUL,
                                               CLASS_USELESS, CLASS_UNPROVEN)}
            for nm in active_names:
                class_counts[info[nm]['class']] += 1

            # Same value-driven target math as rebalance_active_skills: raw over serve_names via
            # _VALUE_CLASSES. n_qualified is kept informational for the UI table.
            n_qualified = sum(
                1 for m in metrics_snap.values()
                if isinstance(m, dict) and (
                    m.get('total_loads', 0) >= 1 or (m.get('ratings') or {}).get('count', 0) >= 1))
            n_valuable = sum(1 for nm in serve_names if info[nm]['class'] in _VALUE_CLASSES)
            raw = round(k * n_valuable)
            evict_threshold = max(min_cap, min(max_cap, raw))
            reenable_target = min(max_cap, raw, n_servable)

            rows = []
            for nm in active_names:
                m = metrics_snap.get(nm) or {}
                r_ = (m.get('ratings') or {}) if isinstance(m, dict) else {}
                n = r_.get('count', 0)
                avg = (r_['sum'] / n) if n else None
                rows.append({'name': nm, 'class': info[nm]['class'], 'score': round(info[nm]['score'], 4),
                             'n': n, 'avg': (round(avg, 3) if avg is not None else None),
                             'L': m.get('total_loads', 0) if isinstance(m, dict) else 0,
                             'A': self._activity_age(m, global_turns_snap, now)})

            # Mirror the real pass's OR-composition EXACTLY (same candidate set, same gates, same
            # D-SAFE cap) so `would_evict` == what a real pass would evict.
            candidates = [nm for nm in active_names if info[nm]['class'] != CLASS_PROTECTED]
            abs_evict = {nm for nm in candidates if info[nm]['class'] in _ABSOLUTE_GATE_CLASSES}
            # Same §3b cap-budget semantics as the real pass: retire NON-VALUABLE actives, bounded by
            # [min_cap, max_cap], so would_evict matches a real pass exactly.
            non_valuable_cands = [nm for nm in candidates if info[nm]['class'] not in _VALUE_CLASSES]
            cap_target = max(active_count - max_cap,                    # honor the hard ceiling
                             min(len(non_valuable_cands),                # retire the junk
                                 max(0, active_count - min_cap)))        # never below the floor
            ordered_cands = sorted(candidates,
                                   key=lambda nm: eviction_rank_key(info[nm]['class'], info[nm]['score'], nm))
            cap_evict = set(ordered_cands[:cap_target])
            try:
                max_ev = int(max_evictions_per_pass)
            except (TypeError, ValueError):
                max_ev = _SKILL_MAX_EVICTIONS_PER_PASS_DEFAULT
            max_ev = min(max(0, max_ev), 1000)
            would_evict_list = sorted(abs_evict | cap_evict,
                                      key=lambda nm: eviction_rank_key(info[nm]['class'], info[nm]['score'], nm))[:max_ev]

            result.update(n_qualified=n_qualified, n_valuable=n_valuable, raw=raw, evict_threshold=evict_threshold,
                          reenable_target=reenable_target, n_servable=n_servable,
                          active_count=active_count, ok=True,
                          skills=rows, class_counts=class_counts,
                          would_evict_absolute_gate=[nm for nm in would_evict_list if nm in abs_evict],
                          would_evict_cap_only=[nm for nm in would_evict_list if nm not in abs_evict],
                          would_evict=list(would_evict_list))
        except Exception as e:  # noqa: BLE001 — preview must never raise
            logger.warning('[SKILLS] compute_rebalance_preview failed (non-critical): %s', e)
            result['error'] = str(e)
        return result

    def _increment_load_count(self, skill_name: str, version: str,
                              agent_selected: bool = False,
                              refresh_load_turn: bool = False) -> None:
        """Increment load counter for a skill+version combo (buffered).

        ``agent_selected=True`` additionally bumps ``agent_selected_loads`` — the
        deliberate subset of ``total_loads`` read by the skill-hint precision demote and
        Thompson bandit (BUG_0356). Only the two deliberate entry points pass it: the
        ``load_skill`` tool and the caller-explicit ``call_agent(load_skill=[...])`` list.
        Harness auto-loads (init AUTO / advisor / basic keyword match / memory-hint) keep
        the default False, so they bump ``total_loads`` / ``last_used`` only.

        BUG_0404 Phase 1: a deliberate load (``agent_selected=True``) additionally refreshes the
        fair-window activity clock (``last_activity_turn`` / ``last_load_turn`` = current global
        turn), mirroring ``_record_rating``. Auto-loads do NOT touch the clock — otherwise
        auto-load-only skills never age to USELESS and the active set bloats.

        Flushes to disk when pending count reaches threshold OR 30 seconds have elapsed.
        """
        promoted = False
        with self._metrics_lock:
            entry = self._metrics.setdefault(skill_name, _fresh_metrics_entry())
            entry['total_loads'] += 1
            if agent_selected:
                # .get() so a legacy hand-built fresh-entry lacking the additive field
                # still increments (BUG_0312 pattern — no schema bump / no migration).
                entry['agent_selected_loads'] = entry.get('agent_selected_loads', 0) + 1
                entry['last_activity_turn'] = self._global_activity_turns
                entry['last_load_turn'] = self._global_activity_turns
                # Cache Phase 2: a deliberate load "confirms" a speculatively prefetched skill,
                # promoting it from probation to demand and dropping its probation marker so it
                # joins the protected LRU working set. Harmless when the cache is off: no skill
                # is ever tagged probation then, so the guard below is always false.
                if entry.get('origin') == ORIGIN_PROBATION:
                    entry['origin'] = ORIGIN_DEMAND
                    entry['prefetched_turn'] = None
                    promoted = True
            elif refresh_load_turn:
                # Advisor-picked loads refresh LRU recency so the cache does not evict actively
                # delegated skills, without inflating deliberate agent_selected_loads.
                entry['last_load_turn'] = self._global_activity_turns
            entry['by_version'][version] = entry['by_version'].get(version, 0) + 1
            # Real "last used" supersedes any migration seed (schema 1.3). Multi-instance
            # last-writer-wins = most recently used; runs under _metrics_lock like the counters.
            entry['last_used'] = _iso_utc(time.time())

            self._pending_flush_count += 1
            flush_needed = self._maybe_flush_metrics()

        # Deferred outside the metrics lock: the telemetry leaf must never be nested under
        # _metrics_lock. A deliberate load that promoted probation→demand is recorded here.
        if promoted:
            tel = self._cache_tel()
            if tel is not None:
                tel.record_skill_cache_promotion()

        if flush_needed:
            self._flush_metrics_to_disk()

    def bump_skill_hints(self, names) -> None:
        """Increment the per-skill HINT counter for each name (buffered, BUG_0189 #5).

        This is the DENOMINATOR of the Gate-4 precision weight in the memory-hint skill
        sub-pipeline — it counts how many times a skill was SUGGESTED to the agent, as
        opposed to ``total_loads`` (the numerator), which counts how many times it was
        ACTUALLY loaded. Kept in the same file-backed store so the two live together.

        Touches only ``hints`` — never ``total_loads`` / ``last_used`` / ``last_activity_turn``.
        A fresh entry uses the same hand-built shape as ``_increment_load_count`` (which
        bypasses ``_default_metrics_entry``), hence the ``.get('hints', 0)`` read tolerates
        an on-disk record that predates this field. Reuses the buffered-flush decision, so
        hints ride the same batched write path as load counts (no extra I/O per turn).
        Lock order: takes ``_metrics_lock`` ONLY — the caller (memory-hint worker) must
        NOT hold ``_write_lock`` or the engine-owned ``_compression_lock`` when calling.
        """
        names = [n for n in (names or []) if n]
        if not names:
            return
        with self._metrics_lock:
            for skill_name in names:
                entry = self._metrics.setdefault(skill_name, _fresh_metrics_entry())
                entry['hints'] = entry.get('hints', 0) + 1
                self._pending_flush_count += 1

            flush_needed = self._maybe_flush_metrics()

        if flush_needed:
            self._flush_metrics_to_disk()

    def _record_rating(self, skill_name: str, rating: float,
                       rater_key: str = '', source: str = '') -> None:
        """Record a quality rating for a skill (buffered, same flush path as load counts).

        ``rater_key`` (BUG_0711): the lineage-rooted, server-stamped identity of the rater.
        When non-empty it is appended (deduped, bounded) to ``ratings['raters']`` and mirrored
        onto the per-version block, giving ``_classify_active``/the candidate gate a
        distinct-rater effective count so one rater cannot satisfy ``n_min`` on its own. Empty
        (the default, and every pre-BUG_0711 caller) → no ``raters`` field written, so
        classification falls back to the raw ``count`` (byte-identical legacy behavior).
        ``source`` tallies provenance ('explicit' today) for audit only; it feeds no gate.

        Per-skill entry gains a compact ``ratings`` sub-dict supporting an average:
        ``{"count": int, "sum": float, "latest": float, "last_version": str}`` — kept
        unchanged for backward compatibility. Schema 1.2 additionally records the rating
        under ``ratings_by_version[<current version>]`` so the candidate decision gate can
        compare per-version histories (the version is resolved from the registry entry, so
        a serving candidate accrues ratings to its own version key). Reuses the metrics
        lock + pending-flush counter.
        """
        with self._metrics_lock:
            entry = self._metrics.setdefault(skill_name, _fresh_metrics_entry())
            ratings = entry.get('ratings') or {'count': 0, 'sum': 0.0, 'latest': None, 'last_version': ''}
            ratings['count'] += 1
            ratings['sum'] = round(ratings['sum'] + rating, 4)
            ratings['latest'] = rating
            version = self._skills_registry.get(skill_name, {}).get('version', '')
            if version:
                ratings['last_version'] = version
                # Per-version history (schema 1.2): the serving version is what gets rated.
                by_version_ratings = entry.setdefault('ratings_by_version', {})
                # dict() copy: the shared _EMPTY_VERSION_RATING constant must never be mutated in place.
                vr = by_version_ratings.get(version) or dict(_EMPTY_VERSION_RATING)
                vr['count'] += 1
                vr['sum'] = round(vr['sum'] + rating, 4)
                vr['latest'] = rating
                # BUG_0711: mirror distinct-rater provenance so the candidate gate can use a
                # per-version distinct-rater effective count. No-op when rater_key is empty.
                _stamp_rater_meta(vr, rater_key, source)
                by_version_ratings[version] = vr
            # BUG_0711: stamp distinct-rater provenance on the aggregate block (drives
            # _classify_active's effective count). No-op when rater_key is empty → the entry
            # stays byte-identical to the pre-change schema (raw-count fallback preserved).
            _stamp_rater_meta(ratings, rater_key, source)
            entry['ratings'] = ratings
            # D-ACT: a rating is a deliberate applied use — reset this skill's activity clock to
            # the current global counter (activity-age A → 0). BUG_0404 Phase 1: deliberate loads
            # now reset it too (see _increment_load_count), so the clock is no longer rating-only.
            # A brand-new skill has no rating until its first real one, so its first rating also
            # seeds A≈0.
            entry['last_activity_turn'] = self._global_activity_turns

            self._pending_flush_count += 1
            flush_needed = self._maybe_flush_metrics()

        if flush_needed:
            self._flush_metrics_to_disk()

    def bump_activity_turn(self) -> None:
        """Advance the persisted cumulative user-turn clock by one (activity clock, research §15).

        In-memory increment under _metrics_lock; disk write only on the existing batched flush
        cadence (_FLUSH_THRESHOLD / _FLUSH_INTERVAL) — same path as load/rating writes, so a single
        turn never forces I/O. Best-effort: never raises (callers wrap in try/except "must never
        break the agent loop"). The counter survives restart/session via the metrics store.
        """
        with self._metrics_lock:
            self._global_activity_turns += 1
            self._pending_flush_count += 1
            flush_needed = self._maybe_flush_metrics()

        if flush_needed:
            self._flush_metrics_to_disk()

    def _activity_age(self, entry: dict, global_turns: int, now: float) -> int:
        """Activity-age A in user-turns since the skill last had a chance (research §15).

        Primary: turns clock — ``A = global_turns - last_activity_turn``. Fallback (D-FALLBACK):
        if the durable counter never advanced (``global_turns == 0``) or this skill has no turn
        stamp yet, degrade to wall-clock via ``last_used``; if neither is available return 0.

        Conservative-by-construction: a frozen/missed clock must keep skills PROTECTED longer,
        NEVER mass-evict. When the turns clock is unusable we fall back (bounded by the rate
        constant); when nothing is available we return 0 → A≈0 → PROTECTED.
        """
        lat = entry.get('last_activity_turn') if isinstance(entry, dict) else None
        if global_turns > 0 and isinstance(lat, int):
            return max(0, global_turns - lat)
        # Wall-clock fallback (rate is an open decision — plan §8 OD-1). Only used when the
        # turns clock is unavailable; a stale last_used still bounds A so it can't spike.
        lu = entry.get('last_used') if isinstance(entry, dict) else None
        if lu:
            try:
                age_s = max(0.0, now - _iso_to_epoch(lu))
                return int(age_s / SKILL_WALLCLOCK_SECONDS_PER_TURN)
            except Exception:
                return 0
        return 0

    def record_rating(self, skill_name: str, rating: float, *,
                      rater_key: str = '', source: str = '') -> None:
        """Public wrapper: validate a 0-10 rating and persist it via ``_record_rating``.

        Raises ValueError for out-of-range ratings so callers can surface the error.

        ``rater_key``/``source`` (BUG_0711, keyword-only so every existing positional call
        stays byte-compatible) carry the server-stamped rater identity + provenance to the
        writer. Callers MUST pass a server-derived value (never a model-supplied tool arg):
        the propose_skill handlers pass the dispatcher-injected lineage-rooted session name.
        Empty → no ``raters`` field is written and classification uses the raw count.
        """
        if not (0.0 <= float(rating) <= 10.0):
            raise ValueError(f"rating must be in [0, 10], got {rating}")
        self._record_rating(skill_name, float(rating), rater_key=rater_key, source=source)
        # Ratings are rare, deliberate events — batch them and a short session
        # (<=4 ratings, exit before the 30s interval) silently loses data.
        # Flush immediately; load counters keep their batched behavior.
        self._flush_metrics_to_disk()

    def record_reflect_skipped(self, skill_name: str, rater: str = '') -> None:
        """BUG_0711: PURE-AUDIT marker that a reflection pass ran for ``skill_name`` but no
        rating landed (the "best-effort → auditable" producer gap). Stamped at the end of the
        reflection-extension budget (the run() finally).

        Deliberately NEVER touches ``ratings`` / ``ratings_by_version`` and is NEVER read by
        ``_classify_active`` or the candidate gate — so it closes the observability gap without
        injecting a fake number into the quality axis. Best-effort: never raises into the loop.
        """
        try:
            with self._metrics_lock:
                entry = self._metrics.setdefault(skill_name, _fresh_metrics_entry())
                audit = entry.get('reflection_audit')
                if not isinstance(audit, list):
                    audit = []
                # Bounded audit trail: keep the most-recent markers so a long-lived skill's
                # audit list cannot grow the metrics file without limit.
                if len(audit) >= 200:
                    audit.pop(0)
                audit.append({'rater': str(rater or ''), 'turn': int(self._global_activity_turns or 0)})
                entry['reflection_audit'] = audit
                self._pending_flush_count += 1
                flush_needed = self._maybe_flush_metrics()
            if flush_needed:
                self._flush_metrics_to_disk()
        except Exception:  # noqa: BLE001 — audit marker must never break the agent loop
            logger.debug('[SKILLS] reflect_skipped audit failed for %s', skill_name, exc_info=True)

    def snapshot_rating_counts(self, names) -> Dict[str, int]:
        """BUG_0711: read the current ``ratings['count']`` for each named skill (best-effort).

        Used by the reflection-skipped audit to detect, after the reflection-extension budget,
        which loaded skills had NO rating added. Read-only under ``_metrics_lock``; never creates
        entries; returns ``{}`` on any error so the audit degrades to a no-op.
        """
        try:
            with self._metrics_lock:
                out: Dict[str, int] = {}
                for nm in names or []:
                    if not nm:
                        continue
                    entry = self._metrics.get(nm) or {}
                    out[nm] = int((entry.get('ratings') or {}).get('count', 0))
                return out
        except Exception:  # noqa: BLE001
            return {}

    # ── Discovery ────────────────────────────────────────────────────────────

    def invalidate_cache(self) -> None:
        """Invalidate the discovery cache so the next scan re-reads from disk.

        Resets both the TTL timestamp and the scan signature under the write lock,
        forcing ``discover()`` to bypass its early-return checks on the next call.
        Call this whenever the registry is cleared or mutated outside of
        ``discover()`` (e.g. when a config handler empties it) so that a later
        rediscovery is not short-circuited by a stale cache hit.
        """
        with self._write_lock:
            self._cache_signature = None
            self._cache_timestamp = 0.0
            # NOTE: _servable_index is deliberately NOT reset here. It is a derived cache
            # rebuilt by discover() whenever the scan signature (which folds in
            # _disabled_names) changes, so a status flip alone leaves it valid — and clearing
            # it would break mid-flow callers that re-enable a skill (invalidate_cache) and
            # then resolve it again before the next discovery.

    def _ensure_discovered(self) -> None:
        """Trigger discovery if cache expired or paths changed (cache-respecting).

        Safe to call from tools — skips if within TTL. Does nothing if no paths configured.
        """
        if not self._skill_paths:
            return
        self.discover(self._skill_paths)

    def discover(self, skill_paths: List[Path]) -> None:
        """Scan directories for SKILL.md files and register their metadata.

        Walks each provided directory looking for `*/SKILL.md` patterns.
        Parses frontmatter (Tier 1) only — full body is loaded lazily.

        Duplicate names are resolved by priority: system < agent-specific < user-defined.

        Args:
            skill_paths: List of root directories to scan for skills.
        """
        # Cache check: TTL first (cheap), then signature (expensive)
        now = time.monotonic()
        if (now - self._cache_timestamp) < self._cache_ttl:
            return
        current_sig = compute_scan_signature(skill_paths, frozenset(self._disabled_names))
        if current_sig == self._cache_signature:
            return

        logger.info('[SKILLS] Starting skill discovery across %d paths', len(skill_paths))

        # Store paths for _ensure_discovered() hot-reload support
        self._skill_paths = list(skill_paths)

        # Phase 1: Scan and parse outside lock (I/O bound)
        collected: list = []
        found_count = 0
        skipped_count = 0
        # Servable name index built as a byproduct of the parse loop below — keyed on both
        # the frontmatter name and the directory name (case-insensitive), first-wins. Built
        # locally and swapped in atomically after the loop so a mid-loop failure leaves the
        # previous index intact (same discipline as the registry swap in Phase 2).
        servable_index: Dict[str, Tuple[Path, dict]] = {}
        # Parallel multi-index of EVERY copy (not just the first-wins servable pick),
        # appended in the same loop below and swapped in atomically with _servable_index so a
        # mid-loop failure leaves the previous multi-index intact. Additive: only get_skill_copies
        # reads it; the serving path is untouched.
        all_skill_paths: Dict[str, List[Tuple[Path, dict]]] = {}

        for root in skill_paths:
            if not root.exists():
                logger.debug('[SKILLS] Skill directory does not exist, skipping: %s', root)
                continue

            # Derive the tier priority for every skill found under this root.
            root_priority = _priority_for_root(root)

            try:
                for skill_dir in root.iterdir():
                    if not skill_dir.is_dir():
                        continue
                    skill_file = skill_dir / 'SKILL.md'
                    if not skill_file.exists():
                        continue

                    try:
                        parsed = parse_skill_file(skill_file)
                    except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                        logger.warning('[SKILLS] Failed to read skill file %s: %s', skill_file, e)
                        skipped_count += 1
                        continue

                    frontmatter = parsed.get('frontmatter', {})
                    name = frontmatter.get('name', skill_dir.name)

                    # Index EVERY servable skill (disabled and platform-incompatible alike)
                    # BEFORE the disabled/platform checks below — _find_servable_skill_path
                    # deliberately does not consult those, so a disabled or platform-skipped
                    # skill must still be resolvable. setdefault keeps first-wins ordering.
                    fm_name = str(frontmatter.get('name') or '').strip()
                    if fm_name:  # never key on an empty frontmatter name
                        servable_index.setdefault(fm_name.lower(), (skill_file, parsed))
                    servable_index.setdefault(skill_dir.name.lower(), (skill_file, parsed))

                    # Record EVERY on-disk copy under each key it resolves to. The
                    # setdefault calls above keep only the first-wins copy; this retains the
                    # shadowed lower-priority copies too, so get_skill_copies can report what
                    # the registry collapsed away. Keys and their empty-name guard mirror the
                    # servable_index above (dir name always, frontmatter name only when
                    # non-empty), and are de-duplicated so a file whose frontmatter name
                    # equals its directory name is never listed twice under the same key.
                    # Reuses this iteration's `parsed` dict by reference — no re-parse, no
                    # extra disk I/O (this is what the parse-call-count guard pins).
                    copy_keys = [skill_dir.name.lower()]
                    if fm_name and fm_name.lower() != skill_dir.name.lower():
                        copy_keys.append(fm_name.lower())
                    for _copy_key in copy_keys:
                        all_skill_paths.setdefault(_copy_key, []).append((skill_file, parsed))

                    if name.lower() in self._disabled_names:
                        # logger.debug("[SKILLS] Skill '%s' is disabled, skipping", name)
                        skipped_count += 1
                        continue

                    if not _skill_matches_platform(frontmatter):
                        logger.debug("[SKILLS] Skill '%s' not compatible with platform %s, skipping", name,
                                     _sys.platform)
                        skipped_count += 1
                        continue

                    collected.append((skill_file, parsed, root_priority))
                    found_count += 1
            except OSError as e:
                logger.warning('[SKILLS] Error scanning %s: %s', root, e)

        # Swap in the servable index atomically (built locally above; a mid-loop failure left
        # the previous index intact). get_all_metadata derives its disabled re-surface list
        # from this index + the live _disabled_names at call time, so it stays correct across
        # status flips without needing its own snapshot.
        self._servable_index = servable_index
        # Swap in the parallel multi-index with the same atomicity discipline.
        self._all_skill_paths = all_skill_paths

        # Phase 2: Clear stale registry + register + rebuild atomically under lock.
        # NOTE (BUG_0020): do NOT clear the matcher index here — _rebuild_index ->
        # build_index is atomic (builds into a local dict, swaps on success), so a
        # failed rebuild leaves the PREVIOUS index intact instead of an empty one.
        with self._write_lock:
            self._skills_registry.clear()

            for skill_file, parsed, priority in collected:
                self._register_single(skill_file, priority=priority, parsed=parsed)

            self._rebuild_index()

        logger.info(
            '[SKILLS] Discovery complete: %d found, %d skipped, %d in registry',
            found_count,
            skipped_count,
            len(self._skills_registry),
        )

        self._cache_signature = current_sig
        self._cache_timestamp = now

    def _build_registry_entry(
        self,
        name: str,
        parsed: dict,
        file_path: Path,
        priority: int,
        version_default: str = '1.0.0',
    ) -> dict:
        """Build the Tier-1 registry-entry dict from parsed skill data.

        Single source of truth for the registry entry shape, shared by discover()
        (via _register_single) and _discard_candidate (incumbent restore). The output
        is byte-identical to both call sites' previous inline dicts; the per-site
        differences (name derivation, priority, version fallback) are passed in as
        arguments and stay at the call sites.
        """
        fm = parsed.get('frontmatter', {})
        return {
            'name': name,
            'description': fm.get('description', ''),
            'source': fm.get('source', ''),
            'triggers': fm.get('triggers', []),
            # parser already normalizes 'version'; version_default is a safety net only
            'version': parsed.get('version', version_default),
            'file_path': str(file_path),
            '_priority': priority,
            # Keep a reference to the full parsed data for lazy loading
            '_parsed_data': parsed,
        }

    def _register_single(
        self,
        skill_file: Path,
        priority: int = _PRIORITY_SYSTEM,
        parsed: Optional[dict] = None,
    ) -> None:
        """Parse and register a single SKILL.md file.

        Args:
            skill_file: Path to the SKILL.md file.
            priority: Priority level for duplicate resolution.
            parsed: Pre-parsed skill data (optional; skips re-parsing if provided).
        """
        if parsed is None:
            try:
                parsed = parse_skill_file(skill_file)
            except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                logger.warning('[SKILLS] Failed to read skill file %s: %s', skill_file, e)
                return

        frontmatter = parsed.get('frontmatter', {})
        name = frontmatter.get('name')
        if not name:
            # Fall back to directory name
            name = skill_file.parent.name
            logger.debug("[SKILLS] Skill file %s has no 'name' in frontmatter, using dir: %s", skill_file, name)

        # Platform & disabled filtering is owned by discover(), which skips those files before
        # parsing (and counts them in its skip metrics). This method is only called from there
        # with an already-filtered file, so the old `if parsed is not None: pass / else: <checks>`
        # branch was unreachable and misleadingly implied a second filter here (BUG_0125).

        existing = self._skills_registry.get(name)
        if existing is not None:
            existing_priority = existing.get('_priority', _PRIORITY_SYSTEM)
            if priority <= existing_priority:
                logger.debug(
                    "[SKILLS] Duplicate skill '%s' (priority %d < %d), skipping",
                    name,
                    priority,
                    existing_priority,
                )
                return
            # logger.debug("[SKILLS] Replacing skill '%s' with higher priority (%d > %d)", name, priority, existing_priority)

        # Store parsed data in registry (Tier 1: frontmatter only; body is lazy-loaded)
        self._skills_registry[name] = self._build_registry_entry(
            name=name,
            parsed=parsed,
            file_path=skill_file,
            priority=priority,
            version_default='1.0.0',
        )

    # ── Index Management ─────────────────────────────────────────────────────

    def _rebuild_index(self) -> None:
        """Rebuild the SkillMatcher inverted index from the full skill set.

        The index is built from the FULL metadata set (active registry skills PLUS
        disabled/inactive skills that still have a servable on-disk file) so that
        ``match_skills(query, include_inactive=True)`` can surface retired skills.
        The historical active-only behavior is preserved by post-filtering in
        ``match_skills`` (see there). Adding disabled skills to the inverted index
        never changes any active skill's score, so the default path stays byte-identical.
        The disk re-surface walk inside ``get_all_metadata`` runs OUTSIDE the registry
        lock (only the registry snapshot is under ``_write_lock``), so this is lock-safe.
        """
        try:
            metadata = self.get_all_metadata(include_active_only=False)
            self._matcher.build_index(metadata)
            self._matcher_index_invalid = False  # healthy shared index again (BUG_0699)
        except Exception as e:
            # BUG_0020: a build failure is a data-integrity problem, not a transient
            # condition — it must be visible at WARNING (DEBUG is off in normal
            # operation). build_index itself is atomic + per-skill isolated, so this
            # catch is the last-resort backstop for unexpected failures.
            # BUG_0699: mark the index invalid so matching degrades to the
            # registry-derived fallback instead of silently scoring against a
            # stale index (phantom skills). The previous index is deliberately
            # NOT cleared — an empty index would collapse match() to zero
            # results, the exact BUG_0020 regression this must not reproduce.
            self._matcher_index_invalid = True
            logger.warning('[SKILLS] Failed to rebuild matcher index; matcher_index marked '
                           'invalid, matching falls back to registry-only scoring: %s', e)

    def _registry_fallback_match(self, query: str, include_inactive: bool = False,
                                 cap: Optional[int] = None,
                                 with_stats: bool = False):
        """Registry-derived scorer used while the shared matcher index is invalid (BUG_0699).

        Called by :meth:`_keyword_match` / the two stats siblings when
        ``_matcher_index_invalid`` is set, i.e. the shared SkillMatcher index may
        describe names the live registry no longer contains. Guarantees:

        - **(a) no phantoms:** candidates are built from the LIVE registry only —
          a name absent from it can never be returned, so every downstream
          consumer (scan_skills, AUTO-mode call_agent, the skill advisor, memory
          hints) sees a registry-resolvable candidate without needing its own
          guard (the BUG_0678 guard stays as defense-in-depth).
        - **(b) no degrade-to-zero:** a non-empty registry still yields matches,
          which is exactly why the stale index must not simply be cleared
          (BUG_0020: ``match()`` returns [] on an empty index).

        Candidates mirror what ``get_all_metadata(include_active_only=False)``
        feeds a healthy rebuild (active registry entries + servable inactive
        re-surface via ``_servable_index``), but are assembled directly from the
        in-memory structures — ``get_all_metadata`` is deliberately NOT reused
        because in the failure scenario it may itself be the failing source.
        The post-filter (inactive drop) + cap contract is identical to the
        healthy :meth:`_keyword_match` path.

        Degradation ladder:
          1. a throwaway :class:`SkillMatcher` built from these candidates —
             reuses the proven G+C3 scorer byte-for-byte (no second scorer to
             drift);
          2. if even that build/match raises (total corruption of the registry
             content), a plain token-overlap scan so any registry skill sharing a
             query term still surfaces.

        Args are as in :meth:`_keyword_match`; when ``with_stats`` is True the
        return is ``(results, n_tokens, n_in_vocab)`` with the counts derived
        from the SAME registry-derived index as the results, satisfying the
        ``match_skills_with_stats`` contract under the invalid flag (the memory
        hint's adaptive floor must never see stale shared-index counts).
        """
        candidates: List[Dict[str, Any]] = []
        with self._write_lock:  # RLock: re-entrant when called under _keyword_match
            present = set()
            for name, data in self._skills_registry.items():
                candidates.append({
                    'name': data.get('name', name),
                    'description': data.get('description', ''),
                    'triggers': data.get('triggers', []),
                })
                present.add(str(data.get('name', name)).lower())
            # Re-surface disabled-but-servable names exactly like get_all_metadata's
            # default path does, so include_inactive=True keeps its healthy contract
            # and IDF mass comes from the same corpus shape as a normal rebuild.
            for nm in sorted({n.lower() for n in self._disabled_names}):
                if nm in present:
                    continue
                hit = self._servable_index.get(nm)
                if hit is None:
                    continue
                _path, parsed = hit
                fm = parsed.get('frontmatter', {})
                candidates.append({
                    'name': nm,
                    'description': fm.get('description', ''),
                    'triggers': fm.get('triggers', []),
                })

        try:
            local = SkillMatcher()
            local.build_index(candidates)
            # Same k semantics as the healthy path: uncapped when the caller
            # asked for a cap (post-truncation below), else the scorer's top-10.
            results, n_tokens, n_in_vocab = local.match_with_stats(
                query, k=None if cap is not None else _TOP_K)
        except Exception as e:
            logger.warning('[SKILLS] Registry fallback scorer failed (%s); '
                           'degrading to token-overlap scan', e)
            tokens = set(_TOKEN_RE.findall((query or '').lower()))
            n_tokens = len(tokens)
            results = []
            vocab = set()
            for cand in candidates:
                vocab.update(kw for kw in _TOKEN_RE.findall(skill_frontmatter_text(
                    cand['name'], cand['description'], cand['triggers']).lower())
                    if len(kw) >= 2)  # match _MIN_TOKEN_LEN so counts stay comparable
            if tokens:
                for cand in candidates:
                    overlap = len(tokens.intersection(
                        _TOKEN_RE.findall(skill_frontmatter_text(
                            cand['name'], cand['description'],
                            cand['triggers']).lower())))
                    if overlap:
                        results.append((cand['name'], overlap / len(tokens)))
                results.sort(key=lambda x: (-x[1], x[0]))
            n_in_vocab = sum(1 for kw in tokens if kw in vocab)

        if not include_inactive:
            # Same live _disabled_names post-filter as the healthy path, so the
            # active-only contract holds byte-for-byte in semantics.
            results = [(name, score) for name, score in results
                       if name.lower() not in self._disabled_names]
        if cap is not None and cap >= 0:
            results = results[:cap]
        if with_stats:
            return results, n_tokens, n_in_vocab
        return results

    # ── Tier 1 Queries (Metadata Only) ───────────────────────────────────────

    def get_skill_metadata(self, skill_name: str) -> Optional[Dict[str, Any]]:
        """Return Tier 1 metadata for a skill by name.

        Args:
            skill_name: The registered skill name.

        Returns:
            Metadata dict or None if not found.
        """
        with self._write_lock:
            return self._skills_registry.get(skill_name)

    def get_installed_version(self, skill_name: str) -> Optional[str]:
        """Return the version in the PRODUCTION ``SKILL.md`` for ``skill_name``, or None.

        Reads disk rather than the registry so a disabled/inactive skill — dropped from the
        registry by ``discover()`` — still reports the version its installed file carries.
        Used by ``propose_skill`` to stop a re-proposal from downgrading a disabled skill
        (BUG_0120). Best-effort: returns None when the file is absent or unreadable.
        """
        _, production_root = self._candidate_dirs()
        skill_file = production_root / skill_name / 'SKILL.md'
        try:
            if skill_file.exists():
                return parse_skill_file(skill_file).get('version')
        except (OSError, UnicodeDecodeError) as e:
            logger.debug('[SKILLS] Could not read installed version for %s: %s', skill_name, e)
        return None

    def get_skill_chars(self, skill_name: str) -> int:
        """Return the body character count for a skill (0 if unavailable).

        Reads from the in-memory ``_parsed_data`` cache populated during discovery.
        No disk I/O — returns 0 if the skill is unknown or its body hasn't been parsed yet.
        """
        with self._write_lock:
            entry = self._skills_registry.get(skill_name)
            if not entry:
                return 0
            parsed = entry.get('_parsed_data')
            return len(parsed.get('body', '')) if parsed else 0

    def get_skill_names(self) -> List[str]:
        """Return a list of all registered skill names.

        Reads under the write lock (same as ``get_skill_metadata``) so a concurrent
        re-scan in ``discover()`` cannot observe the registry mid clear/rebuild and
        return an empty/partial name list.

        Returns:
            List of skill name strings.
        """
        with self._write_lock:
            return list(self._skills_registry.keys())

    def get_advisor_candidate_names(self) -> set:
        """The skill advisor's *choice* surface: active skills + cache-revivable
        inactive skills that are servable on disk (BUG_0408).

        The advisor used to be offered the active registry only, so a skill that the
        skill cache had evicted (``inactive_reason == REASON_CACHE``) was invisible to it
        even though ``load_full_instructions`` could still *serve* it on demand. This
        widens the advisor's view to every skill it may legitimately pick, mirroring the
        exclusions :meth:`prefetch_for_task` applies to cache candidates so the advisor
        never recommends a skill the operator deliberately withheld or one the classifier
        has already flagged as known-bad.

        Exclusions (same predicates as prefetch_for_task, manager.py:2350-2356):
          - env-disabled (``SKILLS_DISABLED``) — never recommend;
          - operator/manual-disabled (metrics ``inactive_reason == REASON_MANUAL``) —
            a human turn-off is honored, the advisor must not resurrect it;
          - ``CLASS_BAD`` *inactive* candidates — known-bad skills are never surfaced.

        ACTIVE registry skills are always included: the active set is the served set, and
        hiding an (already-served) BAD-class active skill from the advisor would change
        served semantics for no benefit — removing it is the rebalancer's job, not the
        advisor's. The BAD veto therefore applies to inactive revivable candidates only,
        exactly matching prefetch_for_task (which only vetoes skills it could *admit*).

        Serve-only / read-only: this never mutates ``_skills_registry``,
        ``_disabled_names`` or metrics, so it cannot grow the active set. It is the single
        source of truth shared by both advisor gates (the candidate list built in
        ``advisor.py`` and the pick-validation gate) so the two cannot drift apart.
        """
        env_disabled = {str(n).lower() for n in SKILLS_DISABLED}
        score_kw = self._scoring_kwargs()
        now = time.time()
        # Snapshot under the locks, then operate on the snapshots (no nested locks, and no
        # lock held across get_all_metadata/_cls_key — same discipline as prefetch_for_task).
        with self._write_lock:
            disabled = {str(n).lower() for n in self._disabled_names}
        with self._metrics_lock:
            global_turns = self._global_activity_turns
            snap = {str(k).lower(): v for k, v in self._metrics.items() if isinstance(v, dict)}

        def _is_bad(entry: dict) -> bool:
            r_ = entry.get('ratings') or {}
            n = r_.get('count', 0)
            avg = (r_['sum'] / n) if n else None
            A = self._activity_age(entry, global_turns, now)
            return skill_classify(n, avg, A, **score_kw['classify']) == CLASS_BAD

        names = set()
        for meta in self.get_all_metadata(include_active_only=False):
            name = (meta.get('name') or '').strip()
            if not name:
                continue
            key = name.lower()
            if key in env_disabled:
                continue
            entry = snap.get(key, {})
            # Only vet the INACTIVE (cache-revivable) candidates; active skills are served
            # as-is. key not in disabled => active registry skill => always on the surface.
            if key in disabled:
                if entry.get('inactive_reason') == REASON_MANUAL:  # operator-disabled: never
                    continue
                if _is_bad(entry):  # hard veto: never speculate on known-bad
                    continue
            names.add(name)
        return names

    def match_skills(self, query: str, include_inactive: bool = False,
                     cap: Optional[int] = None) -> List[Tuple[str, float]]:
        """Public interface for matching skills against a query.

        Rebuilds the matcher index if no skills are registered yet (lazy init).

        Args:
            query: The task text or context to match against.
            include_inactive: When True, retired/disabled skills (persisted
                status=inactive with a servable on-disk file) are included in the
                results. When False (default) only active registry skills are returned —
                the historical behavior. The default path is byte-identical to the
                pre-change behavior: the index is built from the full set, but disabled
                names are filtered out after scoring, and adding disabled skills to the
                inverted index never changes any active skill's score.
            cap: Optional hard limit on the number of results returned (applied AFTER
                the inactive filter). The G+C3 scorer itself truncates to its top-10;
                callers that need a wider candidate window for their own rank-based
                pre-filter (e.g. the skill advisor's 20-candidate cap, which is
                unsatisfiable from a ≤10 result list) pass ``cap`` so the matcher is
                asked for an uncapped ranking and this method truncates to the caller's
                budget instead.

        Returns:
            List of (skill_name, relevance_score) tuples sorted by score descending.
        """
        # Skill selector strategy (Feature: API decision-model skill selector).
        # Read LIVE at call time (not an import-time constant) so a UI change to
        # settings.skill_selector_mode takes effect without restart. When mode is not
        # 'api' we fall through to the byte-identical keyword path below; when it is,
        # the API selector may return a re-ranked list or None (fall back to keyword).
        _settings = getattr(getattr(self, 'pool', None), 'settings', None)
        _selector_mode = getattr(_settings, 'skill_selector_mode', 'keyword') if _settings is not None else 'keyword'
        if _selector_mode == 'api':
            try:
                _api_result = ApiSelector(self).select(query, include_inactive, cap)
            except Exception as e:  # noqa: BLE001 — selector must never block delegation
                logger.warning('[SKILL-SELECTOR] API selector failed; falling back to keyword: %s', e)
                _api_result = None
            if _api_result is not None:
                # Honor the same cap contract as the keyword path so callers that
                # pass `cap` (e.g. the advisor's pre-filter budget) get ≤cap results.
                if cap is not None and cap >= 0:
                    return _api_result[:cap]
                return _api_result
        # mode != 'api' (or the API selector had no opinion): unchanged keyword path.
        return self._keyword_match(query, include_inactive, cap)

    def _keyword_match(self, query: str, include_inactive: bool = False,
                       cap: Optional[int] = None) -> List[Tuple[str, float]]:
        """The pure keyword-matching path (no strategy dispatch).

        This is the historical body of :meth:`match_skills` and is what both the
        default ``keyword`` mode and the API selector's candidate pool / fallback
        use. Calling it directly (rather than re-entering ``match_skills``) is what
        keeps the API selector from recursing when mode == 'api'.
        """
        with self._write_lock:
            if not self._skills_registry and not self._matcher._field_index:
                self._rebuild_index()
            if self._matcher_index_invalid:
                # BUG_0699: the last rebuild failed — the shared index may describe
                # names the live registry no longer holds. Score against the
                # registry directly (no phantoms, never empty while the registry
                # can serve) instead of steering against stale data.
                return self._registry_fallback_match(query, include_inactive, cap)
            # cap (advisor path) needs a ranking wider than the scorer's default top-10,
            # so ask for an uncapped ranking and truncate to `cap` after filtering.
            results = self._matcher.match(query, k=None if cap is not None else _TOP_K)
            if not include_inactive:
                # Preserve the historical active-only contract: the full index now also
                # contains disabled/inactive skills, so drop them. _disabled_names is the
                # live set get_all_metadata uses to re-surface inactive skills, so
                # (full index - _disabled_names) == active registry == old behavior.
                # _disabled_names stores lowercase names at every write site, so match
                # each result's lowercased name against it directly (no temp set needed).
                results = [(name, score) for name, score in results
                           if name.lower() not in self._disabled_names]
            if cap is not None and cap >= 0:
                results = results[:cap]
            return results

    def _keyword_match_with_stats(self, query: str, include_inactive: bool = False,
                                 cap: Optional[int] = None
                                 ) -> Tuple[List[Tuple[str, float]], int, int]:
        """Fast pure-keyword sibling of ``match_skills_with_stats`` (never hits ApiSelector)."""
        if self._matcher_index_invalid:
            # BUG_0699: results AND counts from the same registry-derived fallback
            # (single scorer run) — the memory-hint adaptive floor must never read
            # stale shared-index counts. (Flag read unlocked: if a concurrent
            # successful rebuild flips it mid-call, results/counts stay
            # registry-consistent — worst case is transient provenance, never a
            # phantom.)
            return self._registry_fallback_match(query, include_inactive, cap, with_stats=True)
        results = self._keyword_match(query, include_inactive=include_inactive, cap=cap)
        _, n_tokens, n_in_vocab = self._matcher.match_with_stats(query)
        return results, n_tokens, n_in_vocab

    def match_skills_with_stats(self, query: str, include_inactive: bool = False,
                                cap: Optional[int] = None
                                ) -> Tuple[List[Tuple[str, float]], int, int]:
        """Public passthrough for :meth:`SkillMatcher.match_with_stats`.

        Additive (BUG_0041). Returns ``(results, n_tokens, n_in_vocab)`` where
        ``results`` is byte-identical to ``match_skills(query, include_inactive,
        cap)`` — the same lazy-index-init, the same active-only filter, the same
        ordering and cap. The extra counts let the memory-hint gate length-correct
        its adaptive floor; ``match_skills`` is left untouched so ``scan_skills``
        and AUTO-mode callers observe no change at all.

        Callers that do not need the counts keep using ``match_skills``.

        The counts must come from the matcher's OWN tokenizer/index, so this runs
        the scorer a second time (``match_skills`` already ran it). The cost is
        accepted because only the memory-hint path calls this, once per hinted
        turn. BUG_0230: this method was previously indented inside
        ``_keyword_match`` after its ``return``, so it never existed on the class
        and the caller silently fell back to ``match_skills`` with zero counts.
        """
        results = self.match_skills(query, include_inactive=include_inactive, cap=cap)
        if self._matcher_index_invalid:
            # BUG_0699: shared-index counts are stale (or the rebuild that
            # produced them failed) — derive counts from the same registry the
            # results were produced from. Results stay the match_skills
            # contract's own (registry-safe: its keyword path also falls back).
            # Unlocked flag read: a mid-call flip is transient provenance only,
            # never a phantom (same as _keyword_match_with_stats).
            _, n_tokens, n_in_vocab = self._registry_fallback_match(
                query, include_inactive, cap, with_stats=True)
        else:
            _, n_tokens, n_in_vocab = self._matcher.match_with_stats(query)
        return results, n_tokens, n_in_vocab

    def get_all_metadata(self, include_active_only: bool = False) -> List[Dict[str, Any]]:
        """Return Tier 1 metadata for the scan_skills tool.

        Returns a list of dicts with 'name', 'description', and 'chars' keys, suitable
        for display or matching. Internal fields (_priority, _parsed_data) are excluded.

        ``include_active_only`` (default False): when False (the default) the result is the
        FULL listing — every active registry skill PLUS any disabled/inactive skill that still
        has a servable on-disk file (in production these are absent from the registry because
        ``discover()`` drops them, so they must be re-surfaced here). When True only the active
        registry skills are returned.

        NOTE: callers that want the historical "registry-only" view (e.g. propose_skill.py's
        duplicate-name scan) pass ``include_active_only=True``. The skill advisor and
        _rebuild_index use the default (False) so they see cache-revivable inactive skills —
        see ``get_advisor_candidate_names`` for the advisor's vetted cache-revivable surface.
        """
        with self._write_lock:
            result = []
            present = set()
            for name, data in self._skills_registry.items():
                parsed = data.get('_parsed_data')
                body_len = len(parsed.get('body', '')) if parsed else 0
                result.append({
                    'name': data.get('name', name),
                    'description': data.get('description', ''),
                    'triggers': data.get('triggers', []),
                    'source': data.get('source', 'system'),
                    'version': data.get('version', '1.0.0'),
                    'chars': body_len,
                })
                present.add(str(data.get('name', name)).lower())
        if not include_active_only:
            # Append disabled/inactive skills that still have a servable on-disk file so the
            # default listing is complete. The old code called _find_servable_skill_path +
            # parse_skill_file per disabled name — an O(|disabled| x |corpus|) re-parse walk.
            # Now each name is a single dict lookup into self._servable_index (built once in
            # discover()), so this is O(|disabled|) with no disk I/O and no re-parsing. The
            # index + _disabled_names are read live (not snapshotted at discovery time), which
            # keeps the listing correct across status flips that invalidate the cache without a
            # full re-scan. Dedup by lowercase name to avoid the test-fixture case where a
            # disabled skill is manually kept in the registry. The 'name' key stays the
            # lowercased disabled key (not the frontmatter name) — preserved from the old loop.
            for nm in sorted({n.lower() for n in self._disabled_names}):
                if nm in present:
                    continue
                hit = self._servable_index.get(nm)
                if hit is None:
                    continue
                _path, parsed = hit
                fm = parsed.get('frontmatter', {})
                result.append({
                    'name': nm,
                    'description': fm.get('description', ''),
                    'triggers': fm.get('triggers', []),
                    'source': fm.get('source', 'system'),
                    'version': parsed.get('version', '1.0.0'),
                    'chars': len(parsed.get('body', '')),
                })
        return result

    def get_metrics(self, skill_name: Optional[str] = None) -> Dict[str, Any]:
        """Return activation metrics.

        Args:
            skill_name: If provided, return only that skill's metrics.
                        If None, return all metrics.
        Returns:
            Metrics dict matching the JSON structure.
        """
        with self._metrics_lock:
            if skill_name:
                return self._metrics.get(skill_name, _fresh_metrics_entry())
            return dict(self._metrics)

    def get_pruned_total(self) -> int:
        """BUG_0312 durable global skill-deletion counter (top-level ledger field).

        Public read accessor so the API layer does not reach into the private
        ``_pruned_total`` directly. Read under ``_metrics_lock`` — the lock that
        guards the counter's only writer, ``prune_stale_metrics`` — for a
        consistent snapshot.
        """
        with self._metrics_lock:
            return self._pruned_total

    def metrics_source(self) -> Dict[str, Any]:
        """BUG_0647 provenance of the ledger backing this manager.

        Returns ``{'path', 'mtime', 'generated_at', 'host_root'}``:
          - ``path`` — resolved location of the metrics file (None if it cannot be resolved).
          - ``mtime`` — ISO-8601 UTC last-modified of the file, or None when the file is absent.
          - ``generated_at`` / ``host_root`` — the provenance embedded in the file by the
            writer (``_flush_metrics_to_disk``), or None when the store predates the keys or
            was never written. Read from ``_metrics_provenance`` populated on load.

        Observability-only (surfaced in /api/telemetry hints); best-effort and never raises.
        """
        path: Optional[str] = None
        mtime: Optional[str] = None
        try:
            path = str(self._metrics_file.resolve())
            if self._metrics_file.exists():
                mtime = _iso_utc(self._metrics_file.stat().st_mtime)
        except Exception:  # noqa: BLE001 — accessor must never break a caller
            pass
        prov = self._metrics_provenance or {}
        return {'path': path, 'mtime': mtime,
                'generated_at': prov.get('generated_at'), 'host_root': prov.get('host_root')}

    def get_rating_info(self, skill_name: str) -> tuple:
        """Return (average or None, count) for a skill's ratings under one lock acquisition."""
        with self._metrics_lock:
            ratings = (self._metrics.get(skill_name) or {}).get('ratings') or {}
            count = ratings.get('count', 0)
            if not count:
                return None, 0
            return round(ratings['sum'] / count, 2), count

    def get_rating_average(self, skill_name: str) -> Optional[float]:
        """Return the average quality rating for a skill (0-10), or None if unrated.

        Average = sum / count from the per-skill ``ratings`` sub-dict. Returns None
        when the skill has no ratings entry or its count is zero ("unrated").
        """
        return self.get_rating_info(skill_name)[0]

    # ── Tier 2 Loading (Full Instructions) ───────────────────────────────────

    def load_full_instructions(self, skill_name: str, count_load: bool = True,
                               agent_selected: bool = False,
                               refresh_load_turn: bool = False) -> Optional[str]:
        """Load full SKILL.md body (Tier 2) for a skill.

        Supports case-insensitive matching to tolerate LLM input variations.

        Args:
            skill_name: The registered skill name.
            count_load: When True (default), increment the global per-skill load
                metric on a successful load. Pass False for pure loadability checks
                (e.g. ``_resolve_skill_names``) that must not inflate the metric —
                the real body-load in ``resolve_load_skill`` is what counts.
            agent_selected: When True (and only meaningful with ``count_load=True``),
                ALSO bump ``agent_selected_loads`` — the deliberate subset of
                ``total_loads`` the skill-hint precision demote / bandit read
                (BUG_0356). Set only by the ``load_skill`` tool and the caller-explicit
                ``call_agent(load_skill=[...])`` list; harness auto-loads leave it False.

        Returns:
            Full markdown instructions string, or None if skill not found / not loadable.
        """
        with self._write_lock:
            # Exact match first
            reg = self._skills_registry.get(skill_name)
            if reg is not None:
                pass
            else:
                # Case-insensitive fallback (handles LLM capitalizing names like "Self-Augmentation")
                lower = skill_name.lower()
                for key, entry in self._skills_registry.items():
                    if key.lower() == lower:
                        reg = entry
                        logger.debug("[SKILLS] load_full_instructions: case-insensitive match '%s' -> '%s'", skill_name,
                                     key)
                        break
            if reg is None:
                # Soft-eviction fallback (research §16): an evicted skill is absent from the
                # active registry but still on disk at a servable location — load it on demand
                # so "evict" = soft inactivation, not deletion. STRICTLY WIDENING: this only
                # fires where the registry lookup already failed (previously returned None),
                # and it does NOT re-add the skill to the registry (it stays inactive). A name
                # that is also not in the servable corpus still returns None (no over-broadening).
                sp = self._find_servable_skill_path(skill_name)
                if sp is not None:
                    try:
                        parsed = parse_skill_file(sp)
                        body = parsed.get('body', '')
                        version = parsed.get('version', '1.0.0')
                        if count_load:
                            # §5.3: the fallback counts a real load — using an evicted skill
                            # should give it a chance to be re-rated / re-enabled.
                            self._increment_load_count(skill_name, version, agent_selected=agent_selected,
                                                       refresh_load_turn=refresh_load_turn)
                        logger.debug("[SKILLS] Loaded evicted skill '%s' from servable disk (%d chars)",
                                     skill_name, len(body))
                        return body or None
                    except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                        logger.debug("[SKILLS] Failed to load evicted skill '%s' from %s: %s",
                                     skill_name, sp, e)
                logger.debug("[SKILLS] load_full_instructions: skill '%s' not in registry or on disk "
                             '(registry has %d skills)', skill_name, len(self._skills_registry))
                return None

            version = reg.get('version', '1.0.0')

            # Try lazy load from parsed data first
            parsed = reg.get('_parsed_data')
            if parsed and 'body' in parsed:
                body = parsed['body']
                logger.debug("[SKILLS] Loaded Tier 2 instructions for '%s' (%d chars)", skill_name, len(body))
                if count_load:
                    self._increment_load_count(skill_name, version, agent_selected=agent_selected,
                                               refresh_load_turn=refresh_load_turn)
                return body or None

            # Fallback: re-read from disk
            file_path = reg.get('file_path')
            if file_path:
                try:
                    parsed = parse_skill_file(Path(file_path))
                    reg['_parsed_data'] = parsed
                    body = parsed.get('body', '')
                    logger.debug("[SKILLS] Re-parsed '%s' from disk (%d chars)", skill_name, len(body))
                    if count_load:
                        self._increment_load_count(skill_name, version, agent_selected=agent_selected,
                                                   refresh_load_turn=refresh_load_turn)
                    return body or None
                except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                    # Non-loadable skills are expected during AUTO matching — keep this
                    # at debug level to match the silent-skip behavior of _resolve_skill_names.
                    logger.debug("[SKILLS] Failed to re-parse '%s': %s", skill_name, e)

            return None

    # ── Resolution (load_skill argument handling) ────────────────────────────

    def _resolve_skill_names(
        self,
        load_skill_value: Union[List[str], str, None],
        task_text: str = '',
        context_text: str = '',
    ) -> List[str]:
        """Compute the names of skills that WILL actually load for a given
        ``load_skill`` value, filtered by loadability.

        This is the single source of truth shared by both ``resolve_load_skill``
        (which loads bodies) and ``resolve_load_skill_names`` (which returns
        names), so the two can never drift apart. Loadability checks use
        ``load_full_instructions(..., count_load=False)`` so they do NOT increment
        the global per-skill load metrics (the real body-load in
        ``resolve_load_skill`` does).

        Returns:
            List of skill names that will be loaded (empty if none).
        """
        # Coerce JSON-encoded string arrays into real lists. LLMs sometimes emit
        # load_skill as a JSON-encoded string (e.g. "[\"AUTO\"]") instead of a
        # native list; without this it falls through to the "Unknown string"
        # branch and skills are silently dropped. Bare "AUTO"/"NONE" strings do
        # not start with '[' so they are left untouched.
        if isinstance(load_skill_value, str) and load_skill_value.strip().startswith('['):
            try:
                _decoded = _json.loads(load_skill_value)
            except (ValueError, TypeError):
                _decoded = None  # Not valid JSON — keep original value unchanged
            if isinstance(_decoded, list):
                load_skill_value = _decoded

        # Ensure skills have been discovered before resolving
        self._ensure_discovered()

        # Handle NONE / empty (case-insensitive, whitespace-tolerant)
        if load_skill_value is None or (isinstance(load_skill_value, str) and
                                        load_skill_value.strip().upper() == LOAD_SKILL_NONE):
            return []

        # Handle explicit list of skill names — keep only those that are loadable.
        if isinstance(load_skill_value, list):
            names = []
            for name in load_skill_value:
                body = self.load_full_instructions(name, count_load=False)
                if body:
                    self._reenable_if_disabled(name)  # NEW: re-activate a disabled-but-servable skill
                    names.append(name)
                else:
                    logger.debug("[SKILLS] Skill '%s' not found — silently skipping", name)
            return names

        # Handle AUTO mode (case-insensitive, whitespace-tolerant)
        if isinstance(load_skill_value, str):
            if load_skill_value.strip().upper() == LOAD_SKILL_AUTO:
                query = f"{task_text} {context_text}".strip()
                # Use public API (match_skills) which handles lazy index rebuild
                matches = self.match_skills(query)
                if not matches:
                    logger.debug('[SKILLS] AUTO mode — no matching skills for query')
                    return []

                # matches is already sorted by score descending — cap at the top N.
                names = []
                for name, score in matches:
                    if len(names) >= MAX_AUTO_SKILLS_PER_CALL:
                        break
                    if score < SKILL_MATCH_THRESHOLD:
                        continue
                    body = self.load_full_instructions(name, count_load=False)
                    if body:
                        self._reenable_if_disabled(name)  # NEW: re-activate a disabled-but-servable skill
                        logger.debug("[SKILLS] AUTO loaded skill '%s' (score=%.2f)", name, score)
                        names.append(name)

                return names

            # Unknown string value — treat as NONE
            logger.debug('[SKILLS] Unknown load_skill value: %s', load_skill_value)
            return []

        return []

    def _reenable_if_disabled(self, name: str) -> None:
        """Best-effort re-activation of a disabled skill whose body just resolved.

        Mirrors the runtime ``load_skill`` tool's re-enable (the "Re-enabled" block in
        tools/custom/load_skill.py) — a disabled skill that is explicitly requested is
        re-activated as a side effect of loading rather than silently staying inactive.
        Called from :meth:`_resolve_skill_names` after a successful ``count_load=False``
        loadability check, so a disabled-but-servable skill that is explicitly requested
        (or AUTO-matched) is re-activated instead of silently loading while staying inactive.
        ``enable_skill`` persists status=active and invalidates the discovery cache; it does NOT
        touch ``total_loads`` (the real count happens in :meth:`_load_skill_bodies`), so this
        cannot double-count or corrupt metrics. Best-effort: any failure is logged and swallowed
        so name resolution never breaks.
        """
        try:
            if self.is_skill_disabled(name):
                # Cache: an operator-disabled skill must never be auto-revived by an automatic
                # (AUTO-match / explicit-list) load. cache_evicted and never-disabled skills
                # still revive normally. No-op when the cache is off.
                if self._cache_enabled() and self._inactive_reason(name) == REASON_MANUAL:
                    return
                ok, msg = self.enable_skill(name)
                if not ok:
                    logger.warning("[SKILLS] Could not re-enable '%s' during resolution: %s", name, msg)
        except Exception as e:  # noqa: BLE001 — never break resolution on a re-enable failure
            logger.warning("[SKILLS] Re-enable of '%s' raised during resolution: %s", name, e)

    # ── Task-aware skill cache (prefetch + probation-priority eviction) ──────
    # All methods no-op when skill_cache_active_enabled is off, and run in shadow mode
    # (compute + log, do not mutate) unless a caller passes commit=True. Fire-and-forget
    # best-effort: every failure is swallowed so the cache can never break the agent loop.
    def _cache_enabled(self) -> bool:
        """Master cache switch, read live so a config change applies without restart; falls back
        to the compiled default when no pool/config exists (e.g. a pool-less unit-test manager)."""
        pool = getattr(self, 'pool', None)
        cfg = getattr(pool, 'llm_cfg', None) if pool is not None else None
        if isinstance(cfg, dict) and 'skill_cache_active_enabled' in cfg:
            return bool(cfg['skill_cache_active_enabled'])
        return bool(SKILL_CACHE_ACTIVE_ENABLED)

    def _cache_commit_enabled(self) -> bool:
        """Commit switch (apply decisions vs log-only), read live so a config change applies
        without restart; same fallback shape as _cache_enabled. Only consulted when the cache
        is active — the cache methods short-circuit before reaching it when inactive."""
        pool = getattr(self, 'pool', None)
        cfg = getattr(pool, 'llm_cfg', None) if pool is not None else None
        if isinstance(cfg, dict) and 'skill_cache_commit_enabled' in cfg:
            return bool(cfg['skill_cache_commit_enabled'])
        return bool(SKILL_CACHE_COMMIT_ENABLED)

    def _cache_tel(self):
        """Telemetry collector for the skill-cache counters, or None (a pool-less unit-test
        manager). Cache record calls skip silently when this returns None."""
        return getattr(getattr(self, 'pool', None), 'telemetry', None)

    def _cache_num(self, key: str, default: int) -> int:
        """Numeric cache setting: live llm_cfg override, else the compiled default (clamped at use)."""
        pool = getattr(self, 'pool', None)
        cfg = getattr(pool, 'llm_cfg', None) if pool is not None else None
        if isinstance(cfg, dict) and cfg.get(key) is not None:
            try:
                return int(cfg[key])
            except (TypeError, ValueError):
                return default
        return default

    def _cand_setting(self, key: str, default):
        """Candidate-gate setting: live llm_cfg override, else the compiled default.

        Mirrors _cache_num's pool-safe shape (returns the value as-is so floats and the
        candidate_expiry_policy STRING are honored uncast; the handler/restore path already
        clamps/normalizes what lands in llm_cfg). The ``default`` argument MUST be passed the
        module constant itself (e.g. CANDIDATE_EXPIRY_POLICY), not a literal: it is evaluated
        at CALL time, so a pool-less unit test that monkeypatches the module global still
        overrides it, while a pool-backed run takes the live llm_cfg override (no restart)."""
        pool = getattr(self, 'pool', None)
        cfg = getattr(pool, 'llm_cfg', None) if pool is not None else None
        if isinstance(cfg, dict) and cfg.get(key) is not None:
            return cfg[key]
        return default

    def _cache_target(self) -> int:
        """Desired active-pool size, clamped to the existing [MIN_CAP, MAX_CAP] hard bounds."""
        return max(SKILL_ACTIVE_MIN_CAP,
                   min(SKILL_ACTIVE_MAX_CAP,
                       self._cache_num('skill_cache_target_size', SKILL_CACHE_TARGET_SIZE)))

    def _inactive_reason(self, name: str) -> Optional[str]:
        """Persisted inactive_reason for a skill by any casing (None when active/unknown)."""
        want = str(name).lower()
        with self._metrics_lock:
            for nm, m in self._metrics.items():
                if isinstance(m, dict) and str(nm).lower() == want:
                    return m.get('inactive_reason')
        return None

    def prefetch_for_task(self, task_text: str, *, commit: bool = False) -> List[str]:
        """Task-boundary prefetch: speculatively admit up to top_k inactive skills that match
        task_text, tagged origin=probation, WITHOUT bumping load/hint/rating counters (a prefetch
        is an attempt, not a signal of value). Filters out env-disabled, operator-disabled
        (manual_disabled), already-active, and BAD-classified candidates; ranks survivors by a
        PROTECTED/USEFUL class bonus then recency (last_used) then total_loads — USELESS/UNPROVEN
        get no penalty, the classifier's cache role is veto (BAD) + bonus only.

        Shadow by default (commit=False): logs what it would admit and mutates nothing.
        Returns the decided names; empty when the cache is off or the task text is blank."""
        if not self._cache_enabled() or not (task_text or '').strip():
            return []
        top_k = self._cache_num('skill_cache_prefetch_top_k', SKILL_CACHE_PREFETCH_TOP_K)
        if top_k <= 0:
            return []
        env_disabled = set(SKILLS_DISABLED)
        score_kw = self._scoring_kwargs()
        now = time.time()
        try:
            cands = self._keyword_match(task_text, include_inactive=True, cap=top_k)
        except Exception as e:  # noqa: BLE001 — prefetch must never break the loop
            logger.warning('[SKILL-CACHE] prefetch match failed: %s', e)
            return []
        if not cands:
            return []
        with self._write_lock:
            disabled = {str(n).lower() for n in self._disabled_names}
        with self._metrics_lock:
            global_turns = self._global_activity_turns
            snap = {str(k).lower(): v for k, v in self._metrics.items() if isinstance(v, dict)}

        def _cls_key(entry: dict):
            r_ = entry.get('ratings') or {}
            n = r_.get('count', 0)
            avg = (r_['sum'] / n) if n else None
            A = self._activity_age(entry, global_turns, now)
            return skill_classify(n, avg, A, **score_kw['classify'])

        decided: List[str] = []
        for name, score in cands:
            if SKILL_CACHE_PREFETCH_MIN_SCORE > 0.0 and score < SKILL_CACHE_PREFETCH_MIN_SCORE:
                continue
            key = str(name).lower()
            if key in env_disabled or key not in disabled:  # env-disabled or already active → skip
                continue
            entry = snap.get(key, {})
            if entry.get('inactive_reason') == REASON_MANUAL:  # operator-disabled: never auto-revive
                continue
            if _cls_key(entry) == CLASS_BAD:  # hard veto: never speculate on known-bad
                continue
            if (SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN > 0
                    and (entry.get('hints', 0) or 0) >= SKILL_CACHE_PREFETCH_SPAM_HINTS_MIN
                    and (entry.get('agent_selected_loads', 0) or 0) == 0):
                continue
            decided.append(name)
            if len(decided) >= top_k:
                break
        if not decided:
            return []
        decided.sort(key=lambda nm: (
            1 if _cls_key(snap.get(str(nm).lower(), {})) in _VALUE_CLASSES else 0,
            (snap.get(str(nm).lower(), {}) or {}).get('last_used') or '',
            (snap.get(str(nm).lower(), {}) or {}).get('total_loads', 0),
            str(nm).lower(),
        ), reverse=True)
        decided = decided[:top_k]
        logger.info('[SKILL-CACHE] prefetch%s admitted=%d/%d %s',
                    '' if commit else ' (shadow)', len(decided), top_k, decided)
        tel = self._cache_tel()
        if tel is not None:
            tel.record_skill_cache_prefetch(commit=commit, admitted=len(decided))
        if not commit:
            return decided
        # Apply admission (additive only — never evicts, so it cannot disturb a working agent).
        # Re-validate under the lock: a manual disable landing between the snapshot and now must
        # never be auto-revived (plan §2.5). Only flip skills that survive re-validation.
        admitted: List[str] = []
        with self._write_lock:
            with self._metrics_lock:
                g = self._global_activity_turns
                for name in decided:
                    key = str(name).lower()
                    exact = next((k for k in self._metrics if str(k).lower() == key), None)
                    entry = self._metrics.get(exact) if exact is not None else None
                    if entry is not None and entry.get('inactive_reason') == REASON_MANUAL:
                        continue  # operator disabled it since the snapshot — never auto-revive
                    if entry is None:
                        entry = _default_metrics_entry('active')
                        self._metrics[name] = entry
                    self._disabled_names.discard(key)
                    entry['status'] = 'active'
                    entry['origin'] = ORIGIN_PROBATION
                    entry['prefetched_turn'] = g
                    if entry.get('inactive_reason') == REASON_CACHE:
                        entry['inactive_reason'] = None  # cache-evicted → serving again
                    admitted.append(name)
        if admitted:
            self._refresh_registry_after_flip(admitted=admitted)
        return admitted

    def cache_evict_tick(self, *, commit: bool = False) -> List[str]:
        """Boundary-time eviction tick. When the active pool exceeds the target, retire the worst
        fitters in one probation-priority order:
          1. expired probation (prefetched_turn older than the probation TTL),
          2. remaining probation, oldest-first,
          3. demand skills, least-recently-loaded first,
        bounded by min(SKILL_CACHE_MAX_EVICT_PER_TICK, pool-target) so one tick cannot sweep the
        set. A demand skill deliberately loaded within the fair window is protected this tick.

        Shadow by default (commit=False): logs the chosen victims, mutates nothing. Returns victim
        names; empty when the cache is off or the pool is at/below target."""
        if not self._cache_enabled():
            return []
        max_ev = self._cache_num('skill_cache_max_evict_per_tick', SKILL_CACHE_MAX_EVICT_PER_TICK)
        if max_ev <= 0:
            return []
        ttl = self._cache_num('skill_cache_probation_ttl_turns', SKILL_CACHE_PROBATION_TTL_TURNS)
        target = self._cache_target()
        always_protected = self._always_protected_set()
        pending_cands = {n.lower() for n in self.get_candidate_names()}
        with self._metrics_lock:
            global_turns = self._global_activity_turns
            rows = [(str(k).lower(), {
                'origin': v.get('origin'),
                'prefetched_turn': v.get('prefetched_turn'),
                'last_load_turn': v.get('last_load_turn'),
            }) for k, v in self._metrics.items()
                if isinstance(v, dict) and v.get('status') == 'active']
        tel = self._cache_tel()
        if tel is not None:
            tel.set_skill_cache_active_size(len(rows))
        if len(rows) <= target:
            return []
        budget = min(max_ev, len(rows) - target)
        prob, demand = [], []
        for name, d in rows:
            if name in always_protected or name in pending_cands:
                continue
            if d['origin'] == ORIGIN_PROBATION:
                prob.append((global_turns - (d['prefetched_turn'] or 0), name))
            elif d['last_load_turn'] is None or (global_turns - d['last_load_turn']) > SKILL_FAIR_WINDOW_TURNS:
                # never deliberately loaded (most evictable) or outside the fair window → a victim
                demand.append((d['last_load_turn'] if d['last_load_turn'] is not None else -1, name))
            # else: recently loaded demand → protected this tick (skip entirely)
        # Probation victims go oldest-first: age (global_turns - prefetched_turn) DESCENDING = the
        # earliest-prefetched probation is retired first. (Demand below uses ascending load turn = LRU.)
        expired = sorted([p for p in prob if p[0] > ttl], key=lambda p: (-p[0], p[1]))
        fresh_prob = sorted([p for p in prob if p[0] <= ttl], key=lambda p: (-p[0], p[1]))
        demand.sort(key=lambda p: (p[0], p[1]))  # LRU: least-recently-loaded first
        # Tag each victim with its category in the SAME concatenation order as the previous
        # (expired + fresh_prob + demand)[:budget], so the chosen victims list is byte-for-byte
        # what it was; the tags only add the per-category counts for telemetry.
        tagged = ([(name, 'probation_expired') for _, name in expired]
                  + [(name, 'probation') for _, name in fresh_prob]
                  + [(name, 'demand') for _, name in demand])
        chosen = tagged[:budget]
        victims = [name for name, _ in chosen]
        victims_by_category: Dict[str, int] = {}
        for _name, cat in chosen:
            victims_by_category[cat] = victims_by_category.get(cat, 0) + 1
        if not victims:
            return []
        logger.info('[SKILL-CACHE] evict%s victims=%d pool=%d target=%d %s',
                    '' if commit else ' (shadow)', len(victims), len(rows), target, victims)
        if tel is not None:
            tel.record_skill_cache_evict(commit=commit, victims_by_category=victims_by_category)
        if not commit:
            return victims
        # Re-validate under the lock: a victim may have been re-enabled/loaded since the decision
        # snapshot, so only retire skills that are STILL active when the lock is held.
        evicted: List[str] = []
        with self._write_lock:
            with self._metrics_lock:
                for name in victims:
                    exact = next((k for k in self._metrics if str(k).lower() == name), None)
                    entry = self._metrics.get(exact) if exact is not None else None
                    if entry is None or entry.get('status') != 'active':
                        continue  # re-enabled / gone since the snapshot — don't retire a live skill
                    self._disabled_names.add(str(name).lower())
                    entry['status'] = 'inactive'
                    entry['inactive_reason'] = REASON_CACHE
                    evicted.append(name)
        if evicted:
            self._refresh_registry_after_flip(evicted=evicted)
        return evicted

    def _refresh_registry_after_flip(self, *, admitted: Optional[List[str]] = None,
                                     evicted: Optional[List[str]] = None) -> None:
        """Apply active/inactive flips to the in-memory registry and matcher index.

        Uses ``_servable_index`` in memory when available so cache boundary ticks do not
        re-parse every SKILL.md on disk; falls back to full discovery if no index exists.
        """
        if self._servable_index and (admitted or evicted):
            try:
                evict_set = {str(n).lower() for n in (evicted or [])}
                admit_list = [str(n) for n in (admitted or [])]
                needs_full_scan = False
                with self._write_lock:
                    if evict_set:
                        drop_keys = [k for k in self._skills_registry if k.lower() in evict_set]
                        for k in drop_keys:
                            del self._skills_registry[k]
                    for nm in admit_list:
                        hit = self._servable_index.get(nm.lower())
                        if hit is None:
                            needs_full_scan = True
                            break
                        skill_file, parsed = hit
                        fm = parsed.get('frontmatter', {})
                        if not _skill_matches_platform(fm):
                            continue
                        reg_name = fm.get('name', skill_file.parent.name)
                        prio = _priority_for_root(skill_file.parent.parent)
                        self._skills_registry[reg_name] = self._build_registry_entry(
                            name=reg_name, parsed=parsed, file_path=skill_file, priority=prio)
                    if not needs_full_scan:
                        self._rebuild_index()
                        if self._skill_paths:
                            self._cache_signature = compute_scan_signature(
                                self._skill_paths, frozenset(self._disabled_names))
                            self._cache_timestamp = time.monotonic()
                        return
            except Exception as e:  # noqa: BLE001 — fall back to full discovery on any surprise
                logger.debug('[SKILL-CACHE] incremental refresh fell back to discovery: %s', e)
        self.invalidate_cache()
        try:
            self._ensure_discovered()
        except Exception as e:  # noqa: BLE001 — discovery refresh must never break a cache tick
            logger.warning('[SKILL-CACHE] registry refresh failed: %s', e)

    def resolve_load_skill_names(
        self,
        load_skill_value: Union[List[str], str, None],
        task_text: str = '',
        context_text: str = '',
    ) -> List[str]:
        """Return the names of skills that ``resolve_load_skill`` would load for
        the given arguments (loadability-filtered). Additive helper used by the
        telemetry capture points; shares name-computation with
        ``resolve_load_skill`` so it always matches what is actually injected.
        """
        return self._resolve_skill_names(load_skill_value, task_text, context_text)

    def _load_skill_bodies(
        self,
        load_skill_value: Union[List[str], str, None],
        task_text: str = '',
        context_text: str = '',
    ) -> List[Tuple[str, str]]:
        """Load full instruction bodies for the skills named by ``_resolve_skill_names``.

        Shared body-loading loop behind both ``resolve_load_skill`` and
        ``resolve_load_skill_pairs`` so the two can never drift apart. Each
        successful body-load increments the global per-skill load metric (via
        ``load_full_instructions`` with its default ``count_load=True``).

        BUG_0356: this loop serves BOTH the caller-explicit ``call_agent(load_skill=[...])``
        list (a deliberate choice — the orchestrator names the skills) and the basic
        AUTO keyword-match (harness-driven). Only the explicit shape also bumps
        ``agent_selected_loads``; ``_is_explicit_skill_list`` is the shared predicate the
        engine gate uses too, so the telemetry and the ledger agree on "explicit". The
        AUTO branch is reached only via a bare "AUTO"/None value, which is never an
        explicit list — so AUTO never counts.

        Returns:
            List of ``(skill_name, full_instruction_body)`` tuples, one per
            successfully loaded skill (unresolvable names are dropped).
        """
        pairs: List[Tuple[str, str]] = []
        is_explicit = _is_explicit_skill_list(load_skill_value)
        for name in self._resolve_skill_names(load_skill_value, task_text, context_text):
            body = self.load_full_instructions(name, agent_selected=is_explicit)
            if body:
                pairs.append((name, body))
        return pairs

    def resolve_load_skill(
        self,
        load_skill_value: Union[List[str], str, None],
        task_text: str = '',
        context_text: str = '',
    ) -> List[str]:
        """Resolve the load_skill argument value to actual skill content.

        Args:
            load_skill_value: One of:
                - list[str]: Named skills to load (e.g., ["httpx-connection-pooling"])
                - "AUTO": Auto-match relevant skills from task+context text
                - "NONE": No skill loading
                - None/omitted: Falls back to default behavior (AUTO)
            task_text: Task description for AUTO mode matching.
            context_text: Additional context for AUTO mode matching.

        Returns:
            List of full instruction strings (one per loaded skill).
        """
        # Name-computation and body-loading are shared with resolve_load_skill_pairs
        # via _load_skill_bodies so the two can never drift apart.
        return [body for _name, body in self._load_skill_bodies(load_skill_value, task_text, context_text)]

    def resolve_load_skill_pairs(
        self,
        load_skill_value: Union[List[str], str, None],
        task_text: str = '',
        context_text: str = '',
    ) -> List[Tuple[str, str]]:
        """Like :meth:`resolve_load_skill` but returns ``(name, body)`` pairs.

        The name is preserved alongside each skill's instruction body so callers
        (e.g. system-prompt injection) can label skills by their real name rather
        than a positional index. Name-computation shares the same single source of
        truth as ``resolve_load_skill`` / ``resolve_load_skill_names``, so the two
        never drift apart.

        Returns:
            List of ``(skill_name, full_instruction_body)`` tuples (one per loaded skill).
        """
        return self._load_skill_bodies(load_skill_value, task_text, context_text)

    # ── Dynamic Registration ─────────────────────────────────────────────

    def prevalidate_skill(self, skill_content: str, task_text: str = '') -> Tuple[bool, List[str]]:
        """Pre-approval health check mirroring register_skill_from_content's validate_skill.

        Best-effort screen that runs BEFORE the user-approval prompt so an invalid proposal
        never wastes an approval/security call. Reads the registry under lock (no writes, no
        pending file) and reuses the SAME name derivation + validation_task derivation + upgrade
        name-exclusion as register_skill_from_content's validate_skill path. The authoritative
        re-validation still runs under lock inside register_skill_from_content; this only
        pre-screens.

        Args:
            skill_content: Full SKILL.md content, with the frontmatter name already patched to the
                           authoritative name (as propose_skill passes it).
            task_text: Optional generating-task text for Tier 2 self-match. When empty, falls back
                       to the frontmatter's generated_from_task field — identical to register's
                       `task_text or frontmatter.get('generated_from_task','')`.

        Returns:
            Tuple of (passed, error_messages) — same shape as validate_skill.
        """
        frontmatter, _ = parse_frontmatter(skill_content)
        name = frontmatter.get('name', '')
        # Mirror register's validation_task derivation exactly so Tier 2 self-match behaves
        # identically pre/post approval.
        validation_task = task_text or frontmatter.get('generated_from_task', '')
        with self._write_lock:
            existing = set(self._skills_registry.keys())
        if name and name in existing:
            existing.discard(name)  # upgrade exclusion — mirror register's validate_skill path
        return validate_skill(skill_content, name, existing, validation_task, check_injection=True)

    def _check_skill_firewall(self, skill_content: str):
        """Story firewall (Phase 4 tweak 5). Mirrors GGE ``bridge.validator.check_skill_hygiene``.

        Canon source, in order: instance ``_skill_canon_checker`` callable (tests/embedders),
        then ``AGENT_CASCADE_SKILL_CANON_FILE`` (JSON), then ``AGENT_CASCADE_SKILL_CANON_JSON``
        (inline JSON). Fail-open ONLY when no source is configured at all; a configured-but-
        unreadable/invalid source fails closed. Every decision is logged.
        Returns (allowed, errors).
        """
        import re as _re
        checker = getattr(self, '_skill_canon_checker', None)
        canon = None
        source_name = 'none'
        if callable(checker):
            source_name = 'checker'
        else:
            canon_file = _os.getenv('AGENT_CASCADE_SKILL_CANON_FILE')
            canon_json = _os.getenv('AGENT_CASCADE_SKILL_CANON_JSON')
            if canon_file:
                source_name = f'file:{canon_file}'
                try:
                    canon = _json.loads(Path(canon_file).read_text(encoding='utf-8'))
                except Exception as e:  # noqa: BLE001
                    logger.warning('[FIREWALL] canon file unreadable (%s) — failing closed: %s', canon_file, e)
                    return False, [f'Story firewall: canon source unreadable: {canon_file}']
            elif canon_json:
                source_name = 'env:AGENT_CASCADE_SKILL_CANON_JSON'
                try:
                    canon = _json.loads(canon_json)
                except Exception as e:  # noqa: BLE001
                    logger.warning('[FIREWALL] canon JSON invalid — failing closed: %s', e)
                    return False, ['Story firewall: canon JSON invalid']
            else:
                logger.info('[FIREWALL] no canon source configured — fail-open (allowed)')
                return True, []
        if callable(checker):
            try:
                hits = list(checker(skill_content))
            except Exception as e:  # noqa: BLE001 — a broken checker must fail closed, not open
                logger.warning('[FIREWALL] canon checker raised — failing closed: %s', e)
                return False, [f'Story firewall: canon checker error: {e}']
        else:
            if not isinstance(canon, dict):
                logger.warning('[FIREWALL] canon not a JSON object — failing closed')
                return False, ['Story firewall: canon is not a JSON object']
            terms = []
            for key in ('places', 'items', 'factions'):
                for val in canon.get(key, []) or []:
                    if isinstance(val, str) and len(val.strip()) >= 3:
                        terms.append(val.strip())
            for ch in canon.get('characters', []) or []:
                if isinstance(ch, dict) and isinstance(ch.get('name'), str) and len(ch['name'].strip()) >= 3:
                    terms.append(ch['name'].strip())
            hits = [t for t in terms if _re.search(rf'\b{_re.escape(t)}\b', skill_content, flags=_re.IGNORECASE)]
        if hits:
            logger.info('[FIREWALL] rejected via %s: canon term(s) %s', source_name, hits)
            return False, [f"Story firewall: canon term(s) in proposed skill: {', '.join(hits)}"]
        logger.info('[FIREWALL] allowed via %s', source_name)
        return True, []

    def register_skill_from_content(
        self,
        skill_content: str,
        source: str = 'auto-generated',
        task_text: str = '',
        auto_promote: bool = True,
    ) -> Tuple[bool, List[str]]:
        """Register a skill from raw SKILL.md content.

        Writes to a temp pending location, parses and validates, then promotes
        to the final skills directory. Rebuilds the matcher index under lock.

        Args:
            skill_content: Full SKILL.md content string (frontmatter + body).
            source: Provenance label (default "auto-generated").
            task_text: Optional task text for self-match validation (Tier 2).
            auto_promote: If True, move validated skill to agents/global/skills/.

        Returns:
            Tuple of (success, error_messages).
        """
        logger.info('[SKILLS] Registering skill from content (source=%s)', source)

        # Story firewall: before ANY disk write, so a canon-contaminated proposal
        # never reaches pending/candidate/production stores.
        _fw_ok, _fw_errors = self._check_skill_firewall(skill_content)
        if not _fw_ok:
            return False, _fw_errors

        skill_id = uuid.uuid4().hex
        # Overridable pending root (mirrors _candidates_dir / _production_skills_dir): tests point
        # this at a per-test tmp dir so xdist workers never share/blanket-delete the same tree.
        pending_root = getattr(self, '_pending_dir', None) or Path('agents/global/pending-skills')
        pending_dir = pending_root / skill_id
        pending_dir.mkdir(parents=True, exist_ok=True)
        pending_file = pending_dir / 'SKILL.md'
        pending_file.write_text(skill_content, encoding='utf-8')

        try:
            # 2. Parse
            parsed = parse_skill_file(pending_file)
            frontmatter = parsed.get('frontmatter', {})
            name = frontmatter.get('name', '')
            if not name:
                name = pending_file.parent.name

            # Extract generated_from_task for self-match validation (if task_text not provided)
            validation_task = task_text or frontmatter.get('generated_from_task', '')

            # 3. Validate BEFORE modifying registry. An existing name in ANY tier is an
            # UPGRADE proposal (candidate flow) — the validator's uniqueness check must not
            # reject it, so only truly-new names are passed as "existing".
            with self._write_lock:
                existing_entry = self._skills_registry.get(name)
            upgrade = existing_entry is not None
            existing = set(self._skills_registry.keys())
            if upgrade:
                existing.discard(name)
            passed, errors = validate_skill(skill_content, name, existing, validation_task, check_injection=True)
            if not passed:
                logger.debug("[SKILLS] Validation failed for '%s': %s", name, errors)
                # Clean up pending file
                if pending_file.exists():
                    pending_file.unlink()
                if pending_dir.exists() and not any(pending_dir.iterdir()):
                    pending_dir.rmdir()
                return False, errors

            # 4. Register + promote under lock (atomic write path)
            with self._write_lock:
                # Duplicate resolution (check again under lock)
                existing_entry = self._skills_registry.get(name)
                if existing_entry is not None:
                    # Name exists in ANY tier (production or candidate) → UPGRADE proposal.
                    # Write/replace the candidate file and register it at _PRIORITY_CANDIDATE
                    # (highest), so it immediately takes over serving from whatever version
                    # was winning before. If a candidate already exists its file is replaced
                    # (newest proposal wins); old per-version ratings stay in metrics history.
                    if self._register_candidate_upgrade(name, pending_file, parsed, frontmatter, source):
                        # Same invariant as the new-skill path: on success `errors` holds only
                        # non-blocking warnings (validate_skill early-returned before reaching
                        # here when any structural errors were present) — propagate them.
                        return True, errors
                    # Candidate write failed (I/O error) — do NOT fall through to the
                    # new-skill path: that would overwrite the existing production file
                    # and bypass the candidate flow. Clean up and report the failure.
                    if pending_file.exists():
                        try:
                            pending_file.unlink()
                        except OSError:
                            pass
                    return False, ['Candidate upgrade registration failed (see log)']

                self._skills_registry[name] = {
                    'name': name,
                    'description': frontmatter.get('description', ''),
                    'source': source,
                    'triggers': frontmatter.get('triggers', []),
                    'version': parsed.get('version', '1.0.0'),
                    'file_path': str(pending_file),
                    '_priority': _PRIORITY_SYSTEM,
                    '_parsed_data': parsed,
                }

                # Promote if validated (new skills only — upgrades go through the candidate flow).
                # Use _candidate_dirs()[1] as the production root so both registration paths
                # share one source of truth; in production this is agents/global/skills/.
                if auto_promote and AUTO_SKILL_AUTO_PROMOTE:
                    _, production_root = self._candidate_dirs()
                    target_dir = production_root / name
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target_file = target_dir / 'SKILL.md'
                    # Atomic tmp+replace (NOT rename): the pending staging dir is CWD-relative
                    # while production_root may be overridden to another drive in tests — a
                    # cross-drive rename raises WinError 17. Copying via a same-dir temp file
                    # is Windows-safe and matches the candidate-flow write path.
                    tmp_out = _tmp_sibling(target_file)
                    tmp_out.write_text(pending_file.read_text(encoding='utf-8'), encoding='utf-8')
                    _os.replace(str(tmp_out), str(target_file))
                    self._skills_registry[name]['file_path'] = str(target_file)
                    # The copy (not a move) leaves the pending staging file behind — clean it up.
                    try:
                        if pending_file.exists():
                            pending_file.unlink()
                        if pending_dir.exists() and not any(pending_dir.iterdir()):
                            pending_dir.rmdir()
                    except OSError:
                        pass  # Best-effort cleanup
                    logger.info("[SKILLS] Promoted skill '%s' to %s/", name, production_root / name)
                else:
                    logger.info("[SKILLS] Skill '%s' validated, staying in pending (auto_promote=%s)", name,
                                auto_promote)

                # Rebuild index
                self._rebuild_index()

            # New skills start with NO rating (no synthetic initial-rating seed). A fresh
            # skill/candidate must not begin with a baseline it never earned; its metrics entry is
            # created lazily on the first real rating/load. A rating-less skill has no
            # last_activity_turn, so _activity_age returns 0 → PROTECTED (fair window preserved).

            # On success `errors` holds only non-blocking warnings (validate_skill appends
            # structural errors to the same list but early-returns before reaching here when any
            # are present) — propagate them so callers can surface advisory notes (e.g. the
            # Tier-2 self-match "below threshold" warning, BUG_0017).
            return True, errors

        except Exception as e:
            logger.warning('[SKILLS] Failed to register skill from content: %s', e)
            # Clean up pending file on error
            if pending_file.exists():
                pending_file.unlink()
            if pending_dir.exists() and not any(pending_dir.iterdir()):
                pending_dir.rmdir()
            return False, [f"Registration failed: {e}"]


    def archive_cold_skills(self, cold_days: Optional[int] = None,
                            dry_run: bool = False) -> List[str]:
        """Reversibly move cold global skills into ``<production>/INACTIVE/`` (metrics kept).

        A skill qualifies when it is NOT always-protected, has NO pending candidate, and has
        file mtime older than ``cold_days`` with either:
          - ``total_loads == 0`` and ``ratings.count == 0``, OR
          - ``hints >= SKILL_HINT_USELESS_MIN`` and ``agent_selected_loads == 0``.

        When ``cold_days`` is None, reads ``SKILL_ARCHIVE_COLD_DAYS`` (0 = disabled/no-op).
        Returns the archived (or would-archive when ``dry_run=True``) skill directory names.
        """
        days = SKILL_ARCHIVE_COLD_DAYS if cold_days is None else int(cold_days)
        if days <= 0:
            return []
        _, prod_root = self._candidate_dirs()
        if not prod_root.exists():
            return []
        inactive_root = prod_root / 'INACTIVE'
        cutoff = time.time() - (days * 86400.0)
        always_protected = self._always_protected_set()
        pending_cands = {n.lower() for n in self.get_candidate_names()}
        with self._metrics_lock:
            metrics_snap = {str(k).lower(): v for k, v in self._metrics.items() if isinstance(v, dict)}

        archived: List[str] = []
        for entry_dir in sorted(prod_root.iterdir()):
            if not entry_dir.is_dir() or entry_dir.name == 'INACTIVE':
                continue
            skill_file = entry_dir / 'SKILL.md'
            if not skill_file.exists():
                continue
            key = entry_dir.name.lower()
            if key in always_protected or key in pending_cands:
                continue
            try:
                if skill_file.stat().st_mtime > cutoff:
                    continue
            except OSError:
                continue
            m = metrics_snap.get(key, {})
            loads = int(m.get('total_loads', 0) or 0)
            asl = int(m.get('agent_selected_loads', 0) or 0)
            hints = int(m.get('hints', 0) or 0)
            r_cnt = int(((m.get('ratings') or {}).get('count', 0)) or 0)
            never_used = (loads == 0 and r_cnt == 0)
            spam_ignored = (SKILL_HINT_USELESS_MIN > 0 and hints >= SKILL_HINT_USELESS_MIN and asl == 0)
            if not (never_used or spam_ignored):
                continue
            if not dry_run:
                if not self._move_to_inactive(entry_dir):
                    continue
            archived.append(entry_dir.name)
        if archived and not dry_run:
            with self._write_lock:
                self._rebuild_index()
            self.invalidate_cache()
            logger.info('[SKILLS] Archived %d cold skill(s) (>%dd) to %s', len(archived), days, inactive_root)
        return archived

    def _move_to_inactive(self, skill_dir: Path) -> bool:
        """Move one skill directory into ``<parent>/INACTIVE/`` and drop its registry entry.

        Extracted (BUG_0685) so the cold-archive sweep and the manual retire path share a
        single move implementation. Returns ``False`` when the destination already exists
        (idempotent no-op) or the move fails (``OSError``); ``True`` on a successful move.
        Does NOT rebuild the index or invalidate the discovery cache — batch callers
        (``archive_cold_skills``) and single-shot callers (``archive_skill``) each own that,
        so a multi-skill sweep rebuilds once rather than per skill.
        """
        import shutil
        inactive_root = skill_dir.parent / 'INACTIVE'
        dst = inactive_root / skill_dir.name
        if dst.exists():
            return False
        key = skill_dir.name.lower()
        try:
            inactive_root.mkdir(parents=True, exist_ok=True)
            shutil.move(str(skill_dir), str(dst))
            with self._write_lock:
                drop_keys = [k for k in self._skills_registry if k.lower() == key]
                for k in drop_keys:
                    del self._skills_registry[k]
        except OSError as e:
            logger.warning('[SKILLS] Could not archive skill %s: %s', skill_dir.name, e)
            return False
        return True

    def archive_skill(self, name: str) -> Tuple[bool, str]:
        """Retire one skill by name (BUG_0685): disable it, and hard-move it out of the
        production corpus when it lives directly under the production root.

        Ordering is deliberate:
          1. Refuse always-protected meta-skills and skills with a pending candidate,
             mirroring :meth:`archive_cold_skills`.
          2. ``disable_skill`` FIRST — it validates servable/registered/has-metrics and sets
             ``status=inactive`` + ``inactive_reason=REASON_MANUAL`` (the reason none of the
             five never-auto-revive guards will override), so any failure aborts before a
             file move.
          3. Production-root skill → ``_move_to_inactive`` (hard retire: no longer resolvable
             by discovery, cannot be revived except by a manual file move back) and rebuild +
             invalidate. Non-production location → soft-disable only; the file stays put.

        Returns ``(ok, message)``.
        """
        key = (name or '').strip().lower()
        if not key:
            return False, "skill 'name' is required"
        if key in self._always_protected_set():
            return False, f"skill '{name}' is always-protected and cannot be retired"
        if key in {n.lower() for n in self.get_candidate_names()}:
            return False, f"skill '{name}' has a pending candidate and cannot be retired"

        # Soft-disable first: validates and stamps REASON_MANUAL before touching disk.
        ok, msg = self.disable_skill(name)
        if not ok:
            return False, msg

        # Only skills sitting directly under the production root can be hard-retired (mirrors
        # archive_cold_skills, which only ever walks prod_root). Match case-insensitively.
        _, prod_root = self._candidate_dirs()
        skill_dir = None
        if prod_root.exists():
            for child in prod_root.iterdir():
                if child.is_dir() and child.name.lower() == key:
                    skill_dir = child
                    break
        if skill_dir is not None:
            if not self._move_to_inactive(skill_dir):
                return False, f"skill '{name}' could not be moved to INACTIVE/ (disabled only)"
            with self._write_lock:
                self._rebuild_index()
            self.invalidate_cache()
            return True, f"skill '{name}' retired: archived in INACTIVE/ and marked manual_disabled"
        return True, f"skill '{name}' disabled (non-production location; not moved to INACTIVE/)"

    # ── Candidate flow (live-serving upgrade candidates) ────────────────────

    def _candidate_dirs(self):
        """Return (candidates_root, production_skills_root) for the candidate flow.

        Both default to the CWD-relative agents/global/ layout; tests may override
        via the ``_candidates_dir`` / ``_production_skills_dir`` attributes.
        """
        candidates = getattr(self, '_candidates_dir', None) or _CANDIDATES_DIR
        production = getattr(self, '_production_skills_dir', None) or Path('agents/global/skills')
        return Path(candidates), Path(production)

    def get_candidate_names(self) -> List[str]:
        """Return the names of skills whose registry winner is a candidate file.

        Used by scan_skills to mark pending-decision lines in its no-query listing.
        """
        with self._write_lock:
            return [n for n, e in self._skills_registry.items() if e.get('_priority') == _PRIORITY_CANDIDATE]

    def _register_candidate_upgrade(self, name: str, pending_file: Path, parsed: dict, frontmatter: dict,
                                    source: str) -> bool:
        """Register an upgrade proposal as a live-serving candidate (caller holds _write_lock).

        If a candidate A is already pending for this name, resolves O-vs-A FIRST via
        evaluate_candidates() (while A's file + registry are intact), then seats the new version
        B as the fresh pending candidate. Writes/replace agents/global/candidates/<name>/SKILL.md
        atomically, registers the candidate at _PRIORITY_CANDIDATE (so it immediately takes over
        serving), backfills the incumbent's legacy metrics with ratings_by_version[<incumbent
        version>], and seats B with NO rating (no default seed, no inheritance).

        Called while the caller holds _write_lock; evaluate_candidates() re-acquires it via RLock
        reentrancy, so no deadlock risk.

        Returns True on success (caller returns early); False means the candidate file write
        failed — the caller must NOT fall through to the new-skill path.
        """
        candidates_root, production_root = self._candidate_dirs()
        candidate_dir = candidates_root / name
        candidate_file = candidate_dir / 'SKILL.md'

        # NEW (D-1): detect a pending candidate A BEFORE overwriting anything. If A is already
        # the live-serving candidate for this name, its file + registry entry must stay intact
        # while O-vs-A is resolved — otherwise B's write clobbers A and orphans A's ratings.
        # (Caller holds _write_lock, so direct access needs no re-acquisition.)
        reg = self._skills_registry.get(name)
        a_pending = reg is not None and reg.get('_priority') == _PRIORITY_CANDIDATE

        # Resolve the incumbent version from its PRODUCTION file (the registry entry is
        # about to be replaced by the candidate, so the registry alone can't provide it).
        # Fallback: the pre-existing registry entry's version (covers test setups where the
        # production root isn't the one holding the file on disk).
        prod_file = production_root / name / 'SKILL.md'
        prod_version = self._skills_registry.get(name, {}).get('version') or '1.0.0'
        if prod_file.exists():
            try:
                prod_version = parse_skill_file(prod_file).get('version', prod_version)
            except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                logger.debug('[SKILLS] Candidate upgrade: could not read incumbent version from %s: %s', prod_file, e)

        # NEW (D-1): if a candidate A is already pending, resolve O-vs-A FIRST — while A's file
        # and registry entry are still intact — so the decision runs on A's own accumulated
        # ratings. Reusing evaluate_candidates() keeps every gate invariant (orphan-first,
        # min-ratings hold, disabled-incumbent hold, concurrency re-verification). The caller's
        # _write_lock is held; evaluate_candidates() re-enters it via RLock. A gate hiccup must
        # not fail registration: log and continue to seat B (B then stays pending — over-protective).
        # refresh=False: the registry was just mutated in memory by this caller, so a disk
        # rescan adds nothing and would hold the write lock through a full parse (BUG_0124).
        if a_pending:
            try:
                self.evaluate_candidates(refresh=False)
            except Exception as e:  # noqa: BLE001 — a gate hiccup must not fail registration
                logger.warning('[SKILLS] Pre-seat O-vs-A evaluation failed for %s: %s', name, e)

        # Write/replace B's candidate file (now AFTER the O-vs-A decision, so A is never clobbered
        # before it has been judged).
        try:
            candidate_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(candidate_file, pending_file.read_text(encoding='utf-8'))
        except OSError as e:
            logger.warning('[SKILLS] Failed to write candidate file for %s: %s', name, e)
            return False

        # Legacy incumbent backfill (D4): a schema-1.1 metrics entry lacks
        # ratings_by_version — seed it with the aggregate so the comparison baseline and
        # discard-revert are exact even for pre-1.2 incumbents. Always ensure the key
        # exists (even empty) so per-version lookups never fall back to the aggregate.
        with self._metrics_lock:
            entry = self._metrics.get(name)
            if entry is None:
                # Never-rated skill (no metrics entry at all): create the container so the
                # incumbent's per-version baseline below can exist. Deliberately NO aggregate
                # `ratings` block — inventing one would fabricate evidence (BUG_0121).
                entry = _fresh_metrics_entry()
                self._metrics[name] = entry
            if 'ratings_by_version' not in entry:
                by_version_ratings = {}
                agg = entry.get('ratings')
                if agg and agg.get('count'):
                    by_version_ratings[prod_version] = {
                        'count': agg['count'],
                        'sum': round(agg['sum'], 4),
                        'latest': agg.get('latest')
                    }
                entry['ratings_by_version'] = by_version_ratings
            # BUG_0312: an upgrade candidate = one SKILL.md rewrite / version bump. Counted
            # once per (re-)seated candidate. entry is guaranteed non-None (created above),
            # and may be a bare hand-built dict (bypasses _default_metrics_entry), so read
            # with .get(field, 0). _metrics_lock is a leaf here (caller holds _write_lock).
            entry['updates'] = entry.get('updates', 0) + 1

        new_version = parsed.get('version', '1.0.0')
        if new_version == prod_version:
            logger.warning(
                '[SKILLS] Candidate %s reuses incumbent version %s — per-version ratings will collide (gate compares avg_cand vs avg_prod from the same ratings_by_version key)',
                name, new_version)
        old_winner = self._skills_registry.get(name, {}).get('version', prod_version)
        self._skills_registry[name] = {
            'name': name,
            'description': frontmatter.get('description', ''),
            'source': source,
            'triggers': frontmatter.get('triggers', []),
            'version': new_version,
            'file_path': str(candidate_file),
            '_priority': _PRIORITY_CANDIDATE,
            '_parsed_data': parsed,
        }
        self._rebuild_index()

        # NEW (D-2/D-3): seat B fresh — NO default rating, NO inheritance of A's or O's history.
        # Sets an explicit empty per-version entry so B starts unrated and is held pending until
        # it accrues its own real ratings. Skips the reset on a version collision with O (D-3).
        self._reset_candidate_rating_state(name, new_version, prod_version)

        # Clean up the (now moved) pending staging dir.
        try:
            if pending_file.exists():
                pending_file.unlink()
            if pending_file.parent.exists() and not any(pending_file.parent.iterdir()):
                pending_file.parent.rmdir()
        except OSError:
            pass  # Best-effort cleanup

        logger.info('[SKILLS] Registered \'%s\' as candidate v%s, now serving in place of v%s '
                    '(decision gate active)', name, new_version, old_winner)

        # NOTE (D-1): the trailing self.evaluate_candidates() was REMOVED. When A was pending it
        # is already resolved above (O-vs-A); re-running would only see B (count=0 < min = no-op).
        # On the non-pending path B is fresh (count=0 < min) = guaranteed no-op. The next
        # timer/registration trigger decides B once it has accrued real ratings of its own.

        return True

    def _version_rating_avg(self, skill_name: str, version: str):
        """Return (avg or None, count) for one version's rating history.

        Reads ``ratings_by_version[version]``. Only legacy entries that lack the whole map
        (schema 1.0/1.1) fall back to the aggregate ``ratings`` block (D3). An entry that
        HAS the map but no key for ``version`` means that version is unrated and must NOT
        borrow the aggregate: the aggregate mixes every version, including the serving
        candidate's own samples, which would make the gate compare a candidate with itself
        and promote it (BUG_0121). Returns (None, 0) when unrated.
        """
        with self._metrics_lock:
            entry = self._metrics.get(skill_name) or {}
            by_version = entry.get('ratings_by_version')
            if by_version is None:
                history = entry.get('ratings') or {}  # legacy fallback (no per-version map)
            else:
                history = by_version.get(version) or {}
            count = history.get('count', 0)
            if not count:
                return None, 0
            avg = round(history['sum'] / count, 2)
            # BUG_0711 (Option A′): the decision gate's rating bar (cand_n) gets the DISTINCT
            # RATER effective count when the flag is on and per-version rater data is present,
            # so a single rater re-rating a candidate cannot clear CANDIDATE_MIN_RATINGS alone.
            # The AVERAGE stays over all ratings; flag OFF or no ``raters`` field → raw count
            # (byte-identical to the pre-change return, preserving the existing count-slot pins).
            return avg, _effective_rater_count(history, flag_enabled=_ac_settings.SKILL_DISTINCT_RATER)

    def _reset_candidate_rating_state(self, name: str, version: str, prod_version: str) -> None:
        """Seat a freshly-registered candidate with NO rating (no default seed, no inheritance).

        Unconditionally sets ratings_by_version[version] to an empty {count:0, sum:0.0, latest:None}
        entry so the candidate starts unrated and does NOT inherit any prior per-version history on
        that key. An explicit empty entry (not an absent key) is REQUIRED so _version_rating_avg
        reports the candidate as unrated instead of borrowing the aggregate (D-2, BUG_0121). The
        incumbent's prod_version key is seeded empty when absent for the same reason: a missing key
        would make the incumbent's baseline read the aggregate, which contains the candidate's own
        samples.

        Skipped when version == prod_version (collision with the incumbent — clobbering that key
        would destroy the incumbent's baseline; D-3 / §6). Caller does NOT hold _metrics_lock.
        """
        if version == prod_version:
            return  # collision guard (D-3)
        with self._metrics_lock:
            entry = self._metrics.get(name)
            if entry is None:
                # Never-rated skill: create the container so BOTH version keys below can be
                # written. No aggregate `ratings` block is invented (BUG_0121).
                entry = _fresh_metrics_entry()
                self._metrics[name] = entry
            by_version = entry.setdefault('ratings_by_version', {})
            # The incumbent's key must exist explicitly (even when it is unrated). A MISSING
            # key makes _version_rating_avg borrow the aggregate, which contains the
            # candidate's own samples once it is rated, letting the gate compare a candidate
            # with itself (BUG_0121). setdefault preserves a real history seeded by the
            # legacy backfill in _register_candidate_upgrade.
            by_version.setdefault(prod_version, dict(_EMPTY_VERSION_RATING))
            # dict() copy: never store the shared _EMPTY_VERSION_RATING constant itself (a later
            # _record_rating would mutate it in place).
            by_version[version] = dict(_EMPTY_VERSION_RATING)

    def _remove_candidate_dir(self, name: str) -> None:
        """Delete candidates/<name>/ (best-effort; Windows-safe retries)."""
        candidates_root, _ = self._candidate_dirs()
        candidate_dir = candidates_root / name
        for attempt in range(_CANDIDATE_DIR_RETRIES):
            try:
                if candidate_dir.exists():
                    for child in list(candidate_dir.iterdir()):
                        try:
                            child.unlink()
                        except OSError:
                            pass
                    if not any(candidate_dir.iterdir()):
                        candidate_dir.rmdir()
                return
            except OSError:
                if attempt < _CANDIDATE_DIR_RETRIES - 1:
                    time.sleep(0.1 * (attempt + 1))
        logger.warning('[SKILLS] Could not delete candidate dir for %s', name)

    def _promote_candidate(self, name: str, cand_file: Path, parsed: dict, prod_version: str,
                           aged_out: bool = False) -> None:
        """Promote a candidate over the incumbent (caller holds _write_lock).

        Copies the candidate file over the production file (atomic tmp+replace), deletes
        the candidate dir, updates the registry entry in place back to SYSTEM priority,
        and transfers metrics: total_loads kept, aggregate ratings swapped from the winner,
        per-version history intact for both versions.
        """
        candidates_root, production_root = self._candidate_dirs()
        prod_dir = production_root / name
        prod_file = prod_dir / 'SKILL.md'

        frontmatter = parsed.get('frontmatter', {})
        new_version = parsed.get('version', '1.0.0')
        try:
            prod_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(prod_file, cand_file.read_text(encoding='utf-8'))
        except OSError as e:
            logger.warning('[SKILLS] Candidate promotion file copy failed for %s: %s', name, e)
            return

        self._remove_candidate_dir(name)
        if (candidates_root / name).exists():
            # The copy already landed; a leftover candidate dir would be re-registered by the
            # next discovery and shadow production again. Surface it instead of failing silently.
            logger.warning('[SKILLS] Candidate dir for %s still present after promotion; '
                           'a later discovery may re-register it over the new production file', name)

        # Update the registry entry in place, restoring SYSTEM priority and the production path.
        reg = self._skills_registry.get(name)
        if reg is not None:
            reg.update({
                'description': frontmatter.get('description', reg.get('description', '')),
                'version': new_version,
                'triggers': frontmatter.get('triggers', reg.get('triggers', [])),
                'file_path': str(prod_file),
                '_priority': _PRIORITY_SYSTEM,
                '_parsed_data': parsed,
            })
        self._rebuild_index()

        # Metrics transfer on gate: aggregate ratings mirror the promoted version's history;
        # total_loads and per-version history are untouched.
        with self._metrics_lock:
            entry = self._metrics.get(name)
            if entry is not None:
                winner = (entry.get('ratings_by_version') or {}).get(new_version)
                if winner:
                    entry['ratings'] = {
                        'count': winner['count'],
                        'sum': round(winner['sum'], 4),
                        'latest': winner.get('latest'),
                        'last_version': new_version
                    }
                # Separate rating-gate wins from deadline-expiry promotions.
                if aged_out:
                    entry['aged_out_promotions'] = entry.get('aged_out_promotions', 0) + 1
                else:
                    entry['promotions'] = entry.get('promotions', 0) + 1
                entry['transitions'] = entry.get('transitions', 0) + 1

        avg_cand, cand_n = self._version_rating_avg(name, new_version)
        avg_prod, prod_n = self._version_rating_avg(name, prod_version)
        tel = self._cache_tel()
        if tel is not None and hasattr(tel, 'record_skill_evolution_event'):
            try:
                tel.record_skill_evolution_event(
                    'candidate_aged_out_promoted' if aged_out else 'candidate_promoted',
                    skill_name=name, version=new_version, rating=avg_cand)
            except Exception:
                pass
        logger.info("[SKILLS] Candidate '%s' v%s promoted over v%s (avg %s×%d vs %s×%d)", name, new_version,
                    prod_version, avg_cand, cand_n, avg_prod, prod_n)

    def _discard_candidate(self, name: str, prod_version: str, aged_out: bool = False) -> None:
        """Discard a candidate (caller holds _write_lock).

        Deletes candidates/<name>/ and restores the incumbent to the registry IMMEDIATELY by
        re-parsing its production file — dropping the entry and waiting for the next discovery
        left the skill unservable in the meantime (BUG_0118). Metrics: aggregate ratings revert
        to the incumbent's history (legacy fallback: existing aggregate); total_loads untouched;
        the candidate's per-version entry is kept as evidence.
        """
        self._remove_candidate_dir(name)

        with self._write_lock:
            reg = self._skills_registry.get(name)
            if reg is not None and reg.get('_priority') == _PRIORITY_CANDIDATE:
                _, production_root = self._candidate_dirs()
                prod_file = production_root / name / 'SKILL.md'
                del self._skills_registry[name]
                parsed = None
                if prod_file.exists():
                    try:
                        parsed = parse_skill_file(prod_file)
                    except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                        logger.warning('[SKILLS] Could not restore incumbent %s after discard: %s', name, e)
                if parsed is not None:
                    self._skills_registry[name] = self._build_registry_entry(
                        name=name,
                        parsed=parsed,
                        file_path=prod_file,
                        priority=_PRIORITY_SYSTEM,
                        version_default=prod_version,
                    )
                self._rebuild_index()

        with self._metrics_lock:
            entry = self._metrics.get(name)
            if entry is not None:
                by_version = entry.get('ratings_by_version') or {}
                incumbent_hist = by_version.get(prod_version)
                if incumbent_hist:
                    entry['ratings'] = {
                        'count': incumbent_hist['count'],
                        'sum': round(incumbent_hist['sum'], 4),
                        'latest': incumbent_hist.get('latest'),
                        'last_version': prod_version
                    }
                # else: legacy fallback — keep the existing aggregate as-is
                # Separate rating-gate rejections from deadline-expiry discards.
                if aged_out:
                    entry['aged_out_discards'] = entry.get('aged_out_discards', 0) + 1
                else:
                    entry['discards'] = entry.get('discards', 0) + 1
                entry['transitions'] = entry.get('transitions', 0) + 1

        tel = self._cache_tel()
        if tel is not None and hasattr(tel, 'record_skill_evolution_event'):
            try:
                tel.record_skill_evolution_event(
                    'candidate_aged_out_discarded' if aged_out else 'candidate_discarded',
                    skill_name=name, version=prod_version)
            except Exception:
                pass
        logger.info("[SKILLS] Candidate '%s' discarded (incumbent v%s restored)", name, prod_version)

    def evaluate_candidates(self, refresh: bool = True) -> None:
        """Run the rating-based decision gate for all live-serving candidates.

        Triggers: pool startup after discovery, every new candidate registration, and a
        30s safety-net timer (catches orphaned candidates after manual file deletions and
        out-of-band rating changes). All registry reads/mutations run under _write_lock;
        every gate action re-verifies disk state so concurrent/duplicate triggers cannot
        double-promote or double-discard (idempotent).

        Args:
            refresh: When True (default), let discovery refresh the registry first if the
                on-disk scan signature changed. Pass False when the caller just mutated the
                in-memory registry under _write_lock (candidate registration): a disk rescan
                adds nothing there and would block every reader for its whole duration
                (BUG_0124).

        Decision per candidate: orphan check (incumbent file missing → discard; a disabled
        incumbent still keeps its candidate pending), then once the candidate has >=
        CANDIDATE_MIN_RATINGS ratings, compare averages (2dp): candidate >= incumbent →
        promote; else discard. A candidate that has been pending longer than
        CANDIDATE_MAX_PENDING_DAYS without reaching the bar is promoted as well: it has been
        live-serving since registration, so finalizing the swap changes nothing agents load
        and prevents an unrated candidate from hanging forever (BUG_0118).
        """
        # Refresh via the scan signature instead of invalidate_cache(): the old forced
        # invalidation re-parsed every SKILL.md on every timer tick AND on every candidate
        # registration (whose caller holds _write_lock, stalling readers) — BUG_0124.
        # CAVEAT: _ensure_discovered() honors the discovery cache TTL, so this is NOT a hard
        # re-read of disk — an out-of-band-created candidate file can go undiscovered for up to
        # one extra tick. Convergence relies on SKILL_CACHE_TTL_SECONDS matching
        # CANDIDATE_EVAL_INTERVAL_SECONDS (both 30s) plus the scan signature changing on the
        # next tick; do not lower the TTL below the interval or the guarantee breaks.
        if refresh:
            try:
                self._ensure_discovered()
            except Exception as e:  # noqa: BLE001 — proceed with the current registry on failure
                logger.warning('[SKILLS] Candidate eval discovery refresh failed: %s', e)

        candidates_root, production_root = self._candidate_dirs()

        with self._write_lock:
            candidate_names = [n for n, e in self._skills_registry.items() if e.get('_priority') == _PRIORITY_CANDIDATE]

        for name in candidate_names:
            try:
                prod_file = production_root / name / 'SKILL.md'
                cand_dir = candidates_root / name
                cand_file = cand_dir / 'SKILL.md'

                with self._write_lock:
                    reg = self._skills_registry.get(name)
                    # Idempotency: re-verify the candidate still exists and is registered.
                    if reg is None or reg.get('_priority') != _PRIORITY_CANDIDATE:
                        continue
                    if not cand_file.exists():
                        # Candidate file vanished out-of-band — drop the stale registry entry.
                        del self._skills_registry[name]
                        self._rebuild_index()
                        logger.info("[SKILLS] Candidate '%s' file missing; removed stale registry entry", name)
                        continue
                    candidate_version = reg.get('version', '1.0.0')

                # 0. Orphan check — disk-based: a candidate only exists to upgrade something.
                # A DISABLED incumbent is still an incumbent (it just isn't served), so only
                # a missing production file orphans the candidate.
                # NOTE: this must run BEFORE the rating gate — an orphaned candidate has no
                # incumbent to compare against and would otherwise stay pending forever,
                # shadowing nothing but never being cleaned up.
                if not prod_file.exists():
                    with self._write_lock:
                        if self._skills_registry.get(name, {}).get('_priority') != _PRIORITY_CANDIDATE:
                            continue  # already decided by a concurrent trigger
                        self._discard_candidate(name, '1.0.0')
                    logger.info("[SKILLS] Candidate '%s' orphaned (incumbent file missing) — discarded", name)
                    continue

                # 1. Resolve versions: candidate from registry, incumbent parsed from its file.
                try:
                    prod_version = parse_skill_file(prod_file).get('version', '1.0.0')
                except (FileNotFoundError, OSError, UnicodeDecodeError) as e:
                    logger.debug('[SKILLS] Candidate gate: could not read incumbent version from %s: %s', prod_file, e)
                    prod_version = '1.0.0'
                avg_cand, cand_n = self._version_rating_avg(name, candidate_version)
                avg_prod, prod_n = self._version_rating_avg(name, prod_version)
                if avg_prod is None:
                    avg_prod = 0.0  # unrated incumbent → any rated candidate promotes

                # 2. Gate on minimum ratings. A candidate that has already served longer than
                # CANDIDATE_MAX_PENDING_DAYS without reaching the bar is finalized anyway: it
                # took over serving the moment it registered, so promoting it does not change
                # what agents load — it only stops the candidate dir from hanging forever
                # (BUG_0118). A setting of 0 disables the deadline.
                age_days = self._candidate_age_days(cand_file)
                # Live re-read of the gate constants (fall back to the module constant at CALL time,
                # so pool-less unit tests that monkeypatch it still win): a UI change applies without
                # a pool restart.
                min_r = self._cand_setting('candidate_min_ratings', CANDIDATE_MIN_RATINGS)
                max_pending_days = self._cand_setting('candidate_max_pending_days', CANDIDATE_MAX_PENDING_DAYS)
                expired = bool(max_pending_days and age_days is not None
                               and age_days >= max_pending_days)
                if cand_n < min_r and not expired:
                    # logger.debug("[SKILLS] Candidate '%s' pending decision (%d/%d ratings)", name, cand_n,
                    #             CANDIDATE_MIN_RATINGS)
                    continue

                # 3-5. Compare averages (2dp): better or equal → promote; worse → discard.
                with self._write_lock:
                    reg = self._skills_registry.get(name)
                    if reg is None or reg.get('_priority') != _PRIORITY_CANDIDATE:
                        continue  # concurrent trigger already decided this candidate
                    if not cand_file.exists():
                        del self._skills_registry[name]
                        self._rebuild_index()
                        continue
                    # Q7/E4 guard: an inactive (disabled) incumbent must not be silently
                    # replaced by its candidate. Hold the candidate pending (no promote, no
                    # discard) until the user re-activates the skill.
                    if name.lower() in self._disabled_names:
                        logger.info("[SKILLS] Candidate '%s' held — incumbent is inactive; "
                                    're-activate to allow promotion', name)
                        continue
                    parsed = parse_skill_file(cand_file)
                    expiry_policy = self._cand_setting('candidate_expiry_policy', CANDIDATE_EXPIRY_POLICY)
                    if cand_n < min_r:
                        losing = (cand_n > 0 and prod_n > 0 and avg_cand is not None
                                  and avg_cand < avg_prod)
                        if losing:
                            self._discard_candidate(name, prod_version, aged_out=True)
                            logger.info("[SKILLS] Candidate '%s' v%s aged out after %.1f days losing to "
                                        'incumbent v%s (avg %s×%d vs %s×%d) — discarded',
                                        name, candidate_version, age_days or 0.0, prod_version,
                                        avg_cand, cand_n, avg_prod, prod_n)
                        elif cand_n == 0 and expiry_policy == 'discard':
                            self._discard_candidate(name, prod_version, aged_out=True)
                            logger.info("[SKILLS] Candidate '%s' v%s aged out after %.1f days with 0/%d "
                                        'ratings — discarded (CANDIDATE_EXPIRY_POLICY=discard)',
                                        name, candidate_version, age_days or 0.0, min_r)
                        else:
                            logger.info("[SKILLS] Candidate '%s' v%s aged out after %.1f days with %d/%d "
                                        'ratings — promoting the version that was already serving',
                                        name, candidate_version, age_days or 0.0, cand_n, min_r)
                            self._promote_candidate(name, cand_file, parsed, prod_version, aged_out=True)
                    elif avg_cand is None or avg_cand >= avg_prod:
                        self._promote_candidate(name, cand_file, parsed, prod_version)
                    else:
                        self._discard_candidate(name, prod_version)
                        logger.info("[SKILLS] Candidate '%s' v%s worse than incumbent v%s "
                                    '(avg %s×%d vs %s×%d)', name, candidate_version, prod_version, avg_cand, cand_n,
                                    avg_prod, prod_n)
            except Exception as e:  # noqa: BLE001 — one bad candidate must not stop the rest
                logger.warning('[SKILLS] Candidate evaluation failed for %s: %s', name, e)

        # Best-effort cleanup of metrics entries for skills that no longer exist anywhere.
        # Runs AFTER the gate so a pending candidate (still on disk) is never pruned.
        try:
            self.prune_stale_metrics()
        except Exception as e:  # noqa: BLE001 — cleanup must never break the gate
            logger.warning('[SKILLS] Metrics prune failed (non-critical): %s', e)

    @staticmethod
    def _candidate_age_days(cand_file: Path) -> Optional[float]:
        """Return the candidate ``SKILL.md``'s age in days, or None when it cannot be stat'ed."""
        try:
            return max(0.0, (time.time() - cand_file.stat().st_mtime) / 86400.0)
        except OSError:
            return None

    # ── Auto-skill trigger hook ──────────────────────────────────────────────

    def auto_skill_qualifies(
        self,
        inst,
        turns_effectuated: int,
        loaded_skill_names: Optional[List[str]] = None,
        min_turns: Optional[int] = None,
    ) -> Optional[str]:
        """Pure qualification check + prompt builder for the in-loop auto-skill trigger.

        Returns the built reflection prompt string when all gates pass, else ``None``.
        This method has NO side effects: it does not append anything to the conversation
        and does not set any flag — the engine loop (core.py) owns prompt injection
        (via ``_append_and_log`` + ``llm_messages.append``) and sets the one-shot
        ``inst._auto_skill_proposed`` flag after a successful trigger.

        Gates (all must pass):
          - ``not inst._auto_skill_proposed`` (one-shot; never reset).
          - ``turns_effectuated > min_turns`` (strictly greater — the turns-based gate that
            replaced the legacy tool-call-count and match-score gates). ``min_turns`` is the
            live UI-editable threshold when supplied by core.py, else the import-time
            ``AUTO_SKILL_MIN_TURNS`` constant.
          - skill-creator is loadable from the registry.

        Args:
            inst: The agent instance (flag read under its compression lock).
            turns_effectuated: Number of turns effectuated on this run (inst._current_turn).
            loaded_skill_names: Names of skills loaded for this run (for the prompt's list).
            min_turns: Live turn threshold from pool.settings (UI-editable, no restart).
                ``None`` → fall back to the import-time ``AUTO_SKILL_MIN_TURNS`` constant.

        Returns:
            The reflection prompt string when qualified, else None.
        """
        # Live-read threshold: core.py passes the pool.settings value so a UI change takes
        # effect without restart. Falls back to the import-time constant when not supplied
        # (direct callers / tests that patch the module constant).
        if min_turns is None:
            min_turns = AUTO_SKILL_MIN_TURNS

        with inst._compression_lock:
            if getattr(inst, '_auto_skill_proposed', False):
                return None

        # Gate: strictly greater than the configured turn threshold. Independent of loaded skills
        # and match score (the old tool-call + top-match conditions are intentionally removed).
        if turns_effectuated <= min_turns:
            return None

        # BUG_0677: load_full_instructions is now a PURE loadability gate — the body is no
        # longer embedded in the reflection prompt (the template carries a load-on-demand
        # pointer instead), but if skill-creator cannot be loaded the agent would have no
        # guide to follow when it reaches step 3, so we still require it to resolve.
        creator = self.load_full_instructions('skill-creator', count_load=False)
        if not creator:
            return None

        logger.debug('[AUTO-SKILL] Qualification passed: turns=%d (min=%d)', turns_effectuated, min_turns)
        return _build_auto_skill_reflection_prompt(loaded_skill_names, self)
