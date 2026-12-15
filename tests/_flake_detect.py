"""Flaky-test detection + attribution for the AC pytest suite.

The suite runs under ``-n auto`` (xdist) and expects green. A parallelism flake
surfaces as an ``xdist`` worker crash with *no traceback*, so today it is
indistinguishable from a real regression and triaged by hand. This module adds an
**additive, default-off** layer that answers two questions on every failure:

- *Is it a flake or a regression?*  Re-run the failed test N times on a clean
  **serial** re-run of the same commit. If it ever passes it **flips** (flake);
  if it always fails it **holds** (deterministic regression).
- *What is it riding on?*  Best-effort attribution of the flake's dependency
  (shared state / timing / CPU) so it is fixable.

Safety spine (the four invariants, non-negotiable):

1. A flaky test *flips*, a real regression *holds* — see :func:`classify_reruns`.
2. A deterministically-failing test is NEVER quarantine-eligible — see
   :func:`is_quarantine_eligible`.
3. Report-only by default — the quarantine path only runs when
   ``FLAKY_QUARANTINE_ENABLED`` is on; otherwise nothing is moved or deselected.
4. TTL + owner, hard — any quarantine carries an expiry and a named owner; once
   the TTL lapses the collection hook fails the suite loudly.

Design constraints honored here:

- **No top-level ``import pytest``.** The pure functions unit-test with no live
  pytest session. The plugin only references ``pytest`` inside its methods /
  via the ``config`` it is handed.
- **Guaranteed no behavior change when both flags are off:**
  :func:`maybe_register_plugin` returns without registering when neither
  ``FLAKY_DETECTION_ENABLED`` nor ``FLAKY_QUARANTINE_ENABLED`` is set, so zero
  hooks fire and nothing reads or writes any file.
- **Best-effort I/O.** No helper raises out of a hook; I/O problems are surfaced
  to ``stderr`` (so a silent failure never masks triage) but never abort a run.

Env knobs (all opt-in / documented off-state)::

    FLAKY_DETECTION_ENABLED     1/true/yes -> enable detection + report  (default off)
    FLAKY_QUARANTINE_ENABLED    1/true/yes -> enable TTL quarantine     (default off)
    FLAKY_RERUN_COUNT           serial re-runs per failed test           (default 3)
    FLAKY_QUARANTINE_TTL_HOURS  quarantine lifetime in hours             (default 72)
    FLAKY_OWNER                 owner stamped on a quarantine            (default 'unassigned')
    FLAKY_RERUN_TIMEOUT         per-rerun subprocess timeout in seconds  (default 300)
"""

import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional

# Default on-disk locations. Resolved at *call* time (helpers take ``path=None``
# and fall back to these globals) so tests can monkeypatch them to a temp dir
# without a mutable-default capture bug.
LEDGER_PATH = Path(__file__).parent / '_flaky_ledger.json'
REPORT_PATH = Path(__file__).parent / '_flake_report.json'

# Registered name, asserted absent when both flags are off (default-off invariant).
PLUGIN_NAME = 'flake-detect'


# ---------------------------------------------------------------------------
# Flag reading
# ---------------------------------------------------------------------------

def is_enabled(name: str) -> bool:
    """Read an env flag as a boolean: unset/empty/other -> False.

    ``1/true/yes`` (case-insensitive, whitespace-tolerant) enable a feature; any
    other value leaves it off. Flags are opt-in by default.
    """
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes')


def _env_int(name: str, default: int) -> int:
    """Parse an env var as an int; unset/empty/unparseable -> ``default``.

    A bad value must never crash detection, mirroring the guarded int parsing
    used by the xdist-RAM helper.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        return int(raw)
    except (ValueError, TypeError):
        return default


# Module-level snapshot of the two gates, read once at import (the conftest hook
# decides registration from these). Tests toggle them with monkeypatch instead of
# re-importing the module.
DETECTION_ON = is_enabled('FLAKY_DETECTION_ENABLED')
QUARANTINE_ON = is_enabled('FLAKY_QUARANTINE_ENABLED')


# ---------------------------------------------------------------------------
# Small utils
# ---------------------------------------------------------------------------

def _warn(msg: str) -> None:
    """Best-effort stderr notice so a swallowed I/O error is never truly silent."""
    try:
        sys.stderr.write(f'[flake-detect] {msg}\n')
    except Exception:
        pass


def _utcnow_iso() -> str:
    """Current UTC time as an ISO-8601 string (aware, used for TTL math)."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_iso(value) -> Optional[datetime.datetime]:
    """Parse an ISO-8601 string to an aware UTC datetime, normalizing naive input.

    Naive and aware datetimes cannot be compared directly (TypeError); normalizing
    naive values to UTC keeps TTL comparisons total. Returns ``None`` on bad input
    so callers fail safe (treat the entry as not-expired / not-quarantined) rather
    than raising.
    """
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _test_path(test_id: str) -> Optional[Path]:
    """From a pytest nodeid, return the test file path (``None`` if none)."""
    file_part = test_id.split('::', 1)[0]
    if not file_part:
        return None
    return Path(file_part)


def _detect_commit() -> Optional[str]:
    """Short git SHA of HEAD (best-effort); ``None`` outside a git checkout."""
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--short', 'HEAD'],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip() or None
    except Exception:
        pass
    return None


def _attribution_text(dependency: str) -> str:
    """Human-readable attribution sentence for a dependency tag."""
    return {
        'shared-state': 'rides on shared mutable session/module state',
        'timing': 'rides on a timing/waiting dependency',
        'cpu': 'rides on CPU-bound / load-sensitive runtime',
    }.get(dependency, 'dependency not determined')


# ---------------------------------------------------------------------------
# Ledger / report I/O  (all best-effort, never raise)
# ---------------------------------------------------------------------------

def load_ledger(path=None) -> dict:
    """Read the flaky ledger as a dict. Missing file -> ``{}``; invalid -> ``{}``.

    Never raises: an unreadable ledger must not break a pytest session.
    """
    p = Path(path) if path is not None else LEDGER_PATH
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        _warn(f'ledger unreadable ({exc}) — treating as empty')
        return {}
    if not isinstance(data, dict):
        _warn('ledger is not a JSON object — treating as empty')
        return {}
    return data


def save_ledger(ledger: dict, path=None) -> None:
    """Atomically write the ledger (tmp + rename). Creates the parent dir.

    Best-effort: a write failure is surfaced on stderr but never raised.
    """
    _atomic_write_json(ledger, Path(path) if path is not None else LEDGER_PATH)


def _atomic_write_json(data, path: Path) -> None:
    """Write ``data`` as pretty JSON via a sibling tmp file + ``os.replace``.

    A partially-written ledger could poison a later run; the rename is atomic on
    every supported filesystem. Failure is warned, not raised.
    """
    tmp = path.with_name(path.name + '.tmp')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError) as exc:
        _warn(f'write to {path} failed: {exc}')
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Pure classification / eligibility logic  (the safety spine)
# ---------------------------------------------------------------------------

def classify_reruns(pass_flags: List[bool]) -> str:
    """Classify a set of serial re-run outcomes as ``'flip'`` (flake) or ``'hold'``.

    A flaky test *flips*: if ANY re-run passed it is a flake, not a regression.
    A deterministic failure *holds*: if NO re-run passed (all False — including a
    worker crash that produced no pass) it is a real regression. An empty list is
    a ``'hold'`` (no evidence of a pass is no evidence of a flake).
    """
    return 'flip' if any(pass_flags) else 'hold'


def is_quarantine_eligible(classification: str) -> bool:
    """Only a ``'flip'`` (flip-confirmed flake) is ever quarantine-eligible.

    A ``'hold'`` (regression) is never eligible — this is the invariant that keeps
    quarantine from becoming a rug over deterministic failures.
    """
    return classification == 'flip'


# ---------------------------------------------------------------------------
# Attribution (idea B — the load-bearing part)
# ---------------------------------------------------------------------------

# Most-fixable-first signal patterns, best-effort source scan.
_SHARED_STATE_RE = re.compile(
    r'scope\s*=\s*[\'"](?:session|module)[\'"]|autouse\s*=\s*True',
    re.IGNORECASE,
)
# Strong timing primitives only. Bare ``timeout=`` / ``wait_for(`` are deliberately
# excluded: they appear in hundreds of non-flaky tests and would tag a large share
# of failures with a spurious "timing" dependency, training people to ignore it.
_TIMING_RE = re.compile(
    r'(?i)(time\.sleep\(|asyncio\.sleep\(|threading\.Event\(|'
    r'asyncio\.Event\(|loop\.call_later\(|asyncio\.wait_for\()',
)


def attribute_dependency(signals: dict) -> str:
    """Name a flake's dependency from its signals, most-fixable-first.

    ``signals`` keys (all optional, default absent/False):
    ``shared_mutable_state``, ``uses_timing``, ``cpu_bound``.
    Priority: shared-state > timing > cpu. Returns one of
    ``'shared-state' | 'timing' | 'cpu' | 'unknown'``.
    """
    if signals.get('shared_mutable_state'):
        return 'shared-state'
    if signals.get('uses_timing'):
        return 'timing'
    if signals.get('cpu_bound'):
        return 'cpu'
    return 'unknown'


def _signals_for(test_id: str) -> dict:
    """Best-effort signal scan of a test's source file.

    Reads the test file once and regex-scans for shared-state fixtures and timing
    primitives. ``cpu_bound`` is not inferred from source (too noisy) and is left
    False — it remains available for callers that already know a test is
    compute-bound. Never raises; ``unknown`` is an acceptable answer.
    """
    signals = {'shared_mutable_state': False, 'uses_timing': False, 'cpu_bound': False}
    try:
        path = _test_path(test_id)
        if path is None or not path.exists():
            return signals
        text = path.read_text(encoding='utf-8', errors='ignore')
        signals['shared_mutable_state'] = bool(_SHARED_STATE_RE.search(text))
        signals['uses_timing'] = bool(_TIMING_RE.search(text))
    except Exception as exc:  # never break detection over a bad read
        _warn(f'signal scan failed for {test_id}: {exc}')
    return signals


# ---------------------------------------------------------------------------
# Ledger record + quarantine lifecycle
# ---------------------------------------------------------------------------

def record_outcome(ledger: dict, test_id: str, pass_flags: List[bool],
                   commit, dependency_tag) -> None:
    """Accumulate a test's re-run outcome into the ledger (in-place).

    Records fail/pass counts (the flip-rate), stamps ``last_flip_commit`` ONLY on a
    flip, records the dependency tag, and preserves any existing ``quarantined``
    entry (or initializes it to ``None``).
    """
    entry = dict(ledger.get(test_id) or {})
    entry['fail_count'] = entry.get('fail_count', 0) + pass_flags.count(False)
    entry['pass_count'] = entry.get('pass_count', 0) + pass_flags.count(True)
    if any(pass_flags):  # a flip: note the commit at which it last passed on re-run
        entry['last_flip_commit'] = commit
    if dependency_tag is not None:
        entry['dependency_tag'] = dependency_tag
    entry.setdefault('quarantined', None)
    ledger[test_id] = entry


def quarantine(ledger: dict, test_id: str, now_iso: str,
               ttl_hours: int, owner: str) -> None:
    """Stamp a flip-confirmed test with a TTL'd quarantine (in-place).

    Caller MUST gate on :func:`is_quarantine_eligible` first — this function does
    not re-check (invariant #2 is enforced at the call site in ``detect_and_report``).
    """
    now = _parse_iso(now_iso) or datetime.datetime.now(datetime.timezone.utc)
    till = now + datetime.timedelta(hours=ttl_hours)
    ledger.setdefault(test_id, {})['quarantined'] = {
        'till': till.isoformat(),
        'owner': owner,
    }


def expired_quarantines(ledger: dict, now_iso: str) -> List[str]:
    """Return test_ids whose ``quarantined.till`` has lapsed (<= now).

    A non-empty result must fail the suite loudly (invariant #4): an expired TTL
    cannot quietly keep the suite green. Unparseable ``till`` is treated as not
    expired (fail-safe: never force a failure on malformed data).
    """
    now = _parse_iso(now_iso)
    if now is None:
        return []
    expired = []
    for test_id, entry in ledger.items():
        q = entry.get('quarantined') if isinstance(entry, dict) else None
        if not q:
            continue
        till = _parse_iso(q.get('till'))
        if till is not None and till <= now:
            expired.append(test_id)
    return expired


def write_flake_report(flakes: List[dict], regressions: List[dict], commit,
                       path=None) -> None:
    """Write the report-only artifact (idea B): what flaked, what held, and why.

    Moves nothing. The document shape is fixed for downstream tooling:
    ``{generated, commit, flakes:[...], regressions:[...]}``.
    """
    doc = {
        'generated': _utcnow_iso(),
        'commit': commit,
        'flakes': flakes,
        'regressions': regressions,
    }
    _atomic_write_json(doc, Path(path) if path is not None else REPORT_PATH)


# ---------------------------------------------------------------------------
# Serial re-run (production boundary)
# ---------------------------------------------------------------------------

def _subprocess_rerun(test_id: str) -> bool:
    """Re-run one test on a clean serial pytest invocation of the same commit.

    Strips addopts (so no ``-n auto`` parallelism) and disables the flake plugin
    in the child env to prevent recursion. Returns ``True`` iff the child exited
    green (rc==0). Any launch failure is treated as "did not pass" (a conservative
    no-pass), which classifies toward ``hold`` — never a false flake.
    """
    env = os.environ.copy()
    env['FLAKY_DETECTION_ENABLED'] = '0'
    env['FLAKY_QUARANTINE_ENABLED'] = '0'
    # No ``-p no:xdist``: this repo's conftest defines an xdist hookimpl
    # (``pytest_xdist_auto_num_workers``); unloading xdist makes that hook unknown
    # and the child dies with a PluginValidationError (rc=3) — which would classify
    # *every* failure as a hold. Stripping addopts alone yields a true serial run.
    cmd = [
        sys.executable, '-m', 'pytest', test_id,
        '-o', 'addopts=', '-p', 'no:cacheprovider', '-q',
    ]
    try:
        result = subprocess.run(
            cmd, env=env, capture_output=True,
            timeout=_env_int('FLAKY_RERUN_TIMEOUT', 300),
        )
        return result.returncode == 0
    except Exception as exc:
        _warn(f'serial rerun of {test_id} failed to launch: {exc}')
        return False


# ---------------------------------------------------------------------------
# Orchestrator  (pure + injectable; ``rerun`` lets tests simulate outcomes)
# ---------------------------------------------------------------------------

def detect_and_report(failed_ids: List[str], rerun: Optional[Callable[[str], bool]] = None,
                      rerun_count: Optional[int] = None, commit=None,
                      now_iso: Optional[str] = None, ledger_path=None,
                      report_path=None) -> dict:
    """Re-run each failure serially, classify, attribute, write report + ledger.

    For each failed id: collect N serial re-run outcomes (via ``rerun``); classify
    as flip/hold; on flip attribute the dependency and add to ``flakes``, otherwise
    add to ``regressions`` (never quarantine-eligible). Writes the flake report and
    saves the ledger. Quarantining (opt-in, invariant #2/#3) happens only for flips
    and only when ``QUARANTINE_ON``. ``rerun`` is injected so unit tests simulate
    flips/holds/crashes without spawning xdist subprocesses.

    Returns ``{'flakes': [...], 'regressions': [...], 'quarantined': [...],
    'expired': [...]}``.
    """
    if rerun is None:
        rerun = _subprocess_rerun
    rerun_count = _env_int('FLAKY_RERUN_COUNT', 3) if rerun_count is None else rerun_count
    commit = _detect_commit() if commit is None else commit
    now_iso = now_iso or _utcnow_iso()
    ttl_hours = _env_int('FLAKY_QUARANTINE_TTL_HOURS', 72)
    owner = os.environ.get('FLAKY_OWNER', 'unassigned')

    ledger = load_ledger(ledger_path)
    flakes: List[dict] = []
    regressions: List[dict] = []
    quarantined: List[str] = []

    for test_id in failed_ids:
        try:
            outcomes = [bool(rerun(test_id)) for _ in range(rerun_count)]
        except Exception as exc:  # a broken rerun gives no passes -> conservative hold
            _warn(f'rerun() raised for {test_id}: {exc}')
            outcomes = [False] * rerun_count

        classification = classify_reruns(outcomes)
        if classification == 'flip':
            dependency = attribute_dependency(_signals_for(test_id))
            record_outcome(ledger, test_id, outcomes, commit, dependency)
            flip_rate = (outcomes.count(True) / len(outcomes)) if outcomes else 0.0
            flakes.append({
                'test_id': test_id,
                'flip_rate': flip_rate,
                'classification': classification,
                'dependency': dependency,
                'attribution': _attribution_text(dependency),
                'quarantined': ledger[test_id].get('quarantined'),
            })
        else:
            record_outcome(ledger, test_id, outcomes, commit, None)
            regressions.append({
                'test_id': test_id,
                'classification': classification,
                'note': 'deterministic failure on serial re-run; never quarantine-eligible',
            })

    write_flake_report(flakes, regressions, commit, path=report_path)

    # Invariant #3: report-only by default. Quarantine runs only when explicitly
    # enabled; invariant #2: only flips are ever quarantined.
    if QUARANTINE_ON:
        for flake in flakes:
            if is_quarantine_eligible(flake['classification']):
                quarantine(ledger, flake['test_id'], now_iso, ttl_hours, owner)
                quarantined.append(flake['test_id'])

    save_ledger(ledger, path=ledger_path)
    expired = expired_quarantines(ledger, now_iso)
    return {
        'flakes': flakes,
        'regressions': regressions,
        'quarantined': quarantined,
        'expired': expired,
    }


# ---------------------------------------------------------------------------
# pytest plugin  (pytest referenced only inside methods / via config)
# ---------------------------------------------------------------------------

class FlakeDetectPlugin:
    """Collects failures during a run and reports (and optionally quarantines) them.

    Registered only when a feature flag is on, so an off run has no hooks at all.
    """

    def __init__(self, config):
        self._config = config
        self._failed: List[str] = []
        # nodeids that failed with no longrepr — the xdist worker-crash mode whose
        # missing traceback normally hides the flake. Tracking them lets the summary
        # attribute those crashes (closes the "no traceback" blind spot).
        self._crashed: set = set()

    def pytest_runtest_logreport(self, report):
        """Record a failing call-phase test and flag worker-crash-mode reports.

        Uses ``logreport`` rather than ``makereport``: it receives the finished
        report directly (no hookwrapper / no module-level pytest import) while
        carrying everything we need (``when``, ``failed``, ``longrepr``, ``nodeid``).
        """
        try:
            if not getattr(report, 'failed', False):
                return
            nodeid = report.nodeid
            when = getattr(report, 'when', None)
            longrepr = getattr(report, 'longrepr', None)
            # A normal call-phase failure (when=='call', longrepr is a Repr object)
            # OR an xdist worker-crash report (when is not 'call' and longrepr is a
            # plain str like "worker 'gw1' crashed while running ..."). Crash reports
            # carry NO traceback — that is the blind spot this feature de-hides.
            if when == 'call' or isinstance(longrepr, str):
                if nodeid not in self._failed:  # dedupe: a nodeid can emit both a
                    self._failed.append(nodeid)  # call failure and a crash report
                if when != 'call' and isinstance(longrepr, str):
                    self._crashed.add(nodeid)  # only genuine crash reports count
        except Exception as exc:  # a malformed report must not abort the session
            _warn(f'logreport capture failed: {exc}')

    def pytest_collection_modifyitems(self, config, items):
        """Quarantine TTL gate (opt-in): fail loudly on expired, deselect live.

        Runs only when ``QUARANTINE_ON``. An expired quarantine raises
        ``pytest.UsageError`` (invariant #4) so the suite cannot stay green past the
        TTL; non-expired quarantined tests are deselected as a temporary holding
        pattern.
        """
        if not QUARANTINE_ON:
            return
        if hasattr(config, 'workerinput'):  # an xdist worker re-collects; the controller gates
            return
        try:
            import pytest
        except ImportError:
            return
        now = _utcnow_iso()
        ledger = load_ledger()
        expired = expired_quarantines(ledger, now)
        if expired:
            raise pytest.UsageError(
                '[flake-quarantine] expired quarantine(s): '
                + ', '.join(sorted(expired))
                + ' — re-enable + fix; the suite must not stay green on an expired TTL.'
            )
        quarantine_hits = set()
        for item in items:
            q = ledger.get(item.nodeid, {})
            q = q.get('quarantined') if isinstance(q, dict) else None
            if q:
                till = _parse_iso(q.get('till'))
                if till is not None and till > _parse_iso(now):
                    quarantine_hits.add(item.nodeid)
        if quarantine_hits:
            # In-place mutation is the pytest idiom for this hook (there is no
            # ``pytest_deselect`` API to call). Drop the live quarantined tests so
            # they hold a temporary slot without blocking the run.
            items[:] = [i for i in items if i.nodeid not in quarantine_hits]

    def pytest_sessionfinish(self, session, exitstatus):
        """Run serial re-runs over collected failures, print a one-line summary.

        Best-effort: wrapped so a detection failure never turns a green run red
        (except when an expired quarantine forces exitstatus=1 — invariant #4).
        """
        if hasattr(self._config, 'workerinput'):  # an xdist worker; the controller owns detection
            return
        if not DETECTION_ON and not QUARANTINE_ON:
            return
        if not self._failed:
            return
        try:
            result = detect_and_report(self._failed, now_iso=_utcnow_iso())
            summary = (
                f"[flake-detect] failed={len(self._failed)} "
                f"flakes={len(result['flakes'])} "
                f"regressions={len(result['regressions'])} "
                f"quarantined={len(result['quarantined'])}"
            )
            if self._crashed:
                crashed_flakes = [
                    f for f in result['flakes'] if f['test_id'] in self._crashed
                ]
                crashed_regressions = sum(
                    1 for r in result['regressions'] if r['test_id'] in self._crashed
                )
                deps = ', '.join(sorted({f['dependency'] for f in crashed_flakes})) or 'n/a'
                summary += (
                    f" | worker-crash={len(self._crashed)} re-run serially -> "
                    f"flakes={len(crashed_flakes)} (deps: [{deps}]), "
                    f"regressions={crashed_regressions}"
                )
            if result['expired']:
                summary += f" | EXPIRED_QUARANTINES={result['expired']} -> failing suite"
                session.exitstatus = 1
            print('\n' + summary)
        except Exception as exc:  # detection must never itself become a flake source
            _warn(f'sessionfinish detection guard: {exc}')


def maybe_register_plugin(config):
    """Register the flake-detect plugin ONLY when a feature flag is enabled.

    Default-off invariant: with neither ``FLAKY_DETECTION_ENABLED`` nor
    ``FLAKY_QUARANTINE_ENABLED`` set this returns without registering, so the
    suite runs exactly as before — zero hooks, zero file access.
    """
    if not (DETECTION_ON or QUARANTINE_ON):
        return
    if config.pluginmanager.hasplugin(PLUGIN_NAME):
        return
    config.pluginmanager.register(FlakeDetectPlugin(config), PLUGIN_NAME)
