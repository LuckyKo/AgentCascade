"""Tests for the candidate-promotion gate knobs (skill-UI-knobs task).

Covers the four seams the previous builder was required to prove:
1. Consumer live re-read (skills/manager.py ``_cand_setting``): a pool-backed manager
   takes a live ``llm_cfg`` override (no restart); a pool-less manager still honors the
   monkeypatched module global (the test_bug_0650 contract). ``evaluate_candidates`` is
   driven end-to-end to show a UI change flips gate behavior on the SAME manager instance.
2. Persist write/read symmetry (pool/config_persist.py): the new keys are in the
   registry-derived save list AND explicitly restored/clamped on load. A real save->load
   round-trip is driven through the production code (save writes raw, load clamps).
3. Pure clamp/normalize helpers (settings.clamp_candidate_setting /
   normalize_candidate_expiry_policy).
4. web_ui/index.html DOM placement: the 8 skill-cache formula inputs are wrapped in a
   display:none div; skill_fair_window_turns / skill_max_evictions_per_pass stay visible.
"""

import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from agent_cascade.constants import NON_LLM_KEYS, POOL_SETTINGS_TO_BROADCAST
from agent_cascade.skills.manager import SkillManager


# ── 1. Live re-read: _cand_setting ──────────────────────────────────────────────

def _pool_backed_mgr(llm_cfg: dict) -> SkillManager:
    """SkillManager carrying a pool double whose llm_cfg drives the live read.

    SimpleNamespace (not MagicMock): _cand_setting guards with
    ``isinstance(cfg, dict) and cfg.get(key) is not None``, so a real dict is required;
    a bare MagicMock would auto-create truthy attrs and mask the fallback branches."""
    m = SkillManager()
    m.pool = SimpleNamespace(llm_cfg=llm_cfg)
    return m


def test_cand_setting_pool_backed_live_override():
    """Pool-backed: _cand_setting returns the live llm_cfg value, and re-reads it on
    every call — changing llm_cfg changes the value without a restart."""
    m = _pool_backed_mgr({
        'candidate_min_ratings': 9,
        'candidate_expiry_policy': 'discard',
        'candidate_max_pending_days': 3.5,
    })
    assert m._cand_setting('candidate_min_ratings', 5) == 9
    assert m._cand_setting('candidate_expiry_policy', 'promote') == 'discard'
    assert m._cand_setting('candidate_max_pending_days', 14.0) == 3.5

    # Live mutation of the same dict (as the config handler would do) — no restart.
    m.pool.llm_cfg['candidate_min_ratings'] = 2
    m.pool.llm_cfg['candidate_expiry_policy'] = 'promote'
    m.pool.llm_cfg['candidate_max_pending_days'] = 0.0
    assert m._cand_setting('candidate_min_ratings', 5) == 2
    assert m._cand_setting('candidate_expiry_policy', 'promote') == 'promote'
    assert m._cand_setting('candidate_max_pending_days', 14.0) == 0.0


def test_cand_setting_pool_backed_none_value_falls_back_to_default():
    """A key present in llm_cfg but set to None is treated as absent (the ``.get(key) is
    not None`` guard), falling back to the passed default — never returns None."""
    m = _pool_backed_mgr({'candidate_min_ratings': None})
    assert m._cand_setting('candidate_min_ratings', 7) == 7


def test_cand_setting_pool_less_honors_module_global(monkeypatch):
    """Pool-less contract (test_bug_0650): with no pool, _cand_setting returns the
    ``default`` argument, which the caller passes as the MODULE CONSTANT evaluated at CALL
    time — so monkeypatching the module global still wins. This is the existing behavior
    that must not regress when the pool-backed path was added."""
    from agent_cascade.skills import manager as mgr_mod

    m = SkillManager()  # no .pool attribute at all
    assert getattr(m, 'pool', None) is None

    monkeypatch.setattr(mgr_mod, 'CANDIDATE_MIN_RATINGS', 42)
    monkeypatch.setattr(mgr_mod, 'CANDIDATE_EXPIRY_POLICY', 'discard')
    monkeypatch.setattr(mgr_mod, 'CANDIDATE_MAX_PENDING_DAYS', 99.0)

    # The default arg IS the (patched) module global, read at call time.
    assert m._cand_setting('candidate_min_ratings', mgr_mod.CANDIDATE_MIN_RATINGS) == 42
    assert m._cand_setting('candidate_expiry_policy', mgr_mod.CANDIDATE_EXPIRY_POLICY) == 'discard'
    assert m._cand_setting('candidate_max_pending_days', mgr_mod.CANDIDATE_MAX_PENDING_DAYS) == 99.0


def test_cand_setting_pool_without_llm_cfg_falls_back():
    """Pool present but no (or non-dict) llm_cfg: still falls back to the default, so a
    half-built pool double never crashes the gate."""
    m = SkillManager()
    m.pool = SimpleNamespace(llm_cfg=None)
    assert m._cand_setting('candidate_min_ratings', 5) == 5
    m.pool = SimpleNamespace()  # no llm_cfg attribute
    assert m._cand_setting('candidate_min_ratings', 5) == 5


# ── Live gate behavior: candidate_min_ratings flips evaluate_candidates (no restart) ──

def _skill_md(name: str, version: str, body_marker: str) -> str:
    return (
        f'---\nname: {name}\ndescription: "Test skill for candidate gate verification"\n'
        f'version: "{version}"\ntriggers:\n  - "gate"\n  - "candidate"\n---\n\n'
        f'## Goal\n{body_marker} ' + ('details ' * 25) + '\n'
    )


def _seed_young_candidate(tmp_path, monkeypatch, name, cand_n: int) -> SkillManager:
    """Pool-backed manager with an incumbent + a young (1-day) upgrade candidate whose
    candidate version has ``cand_n`` ratings, average above the incumbent's."""
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'skills-metrics.json'))
    m = SkillManager()
    m.pool = SimpleNamespace(llm_cfg={})  # pool-backed so the live read is active
    m._candidates_dir = tmp_path / 'candidates'
    m._production_skills_dir = tmp_path / 'skills'
    m._pending_dir = tmp_path / 'pending'

    prod_dir = m._production_skills_dir / name
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / 'SKILL.md').write_text(_skill_md(name, '1.0.0', 'INCUMBENT_BODY'), encoding='utf-8')
    m.discover([m._production_skills_dir])
    ok, errs = m.register_skill_from_content(_skill_md(name, '1.0.1', 'CANDIDATE_BODY'))
    assert ok, errs
    cand_file = m._candidates_dir / name / 'SKILL.md'
    old = time.time() - 1 * 86400  # young — never expired by the (default) 14-day deadline
    os.utime(cand_file, (old, old))
    with m._metrics_lock:
        m._metrics[name]['ratings_by_version']['1.0.0'] = {'count': 3, 'sum': 15.0, 'latest': 5.0}  # avg 5.00
        m._metrics[name]['ratings_by_version']['1.0.1'] = {'count': cand_n, 'sum': 8.0 * cand_n, 'latest': 8.0}  # avg 8.00
    return m


def test_candidate_min_ratings_live_flip(tmp_path, monkeypatch):
    """The SAME pool-backed manager, same candidate: a HIGH candidate_min_ratings leaves it
    pending; lowering it in llm_cfg (as a UI change would, no restart) lets the decision
    gate promote the better candidate. Proves the live re-read reaches the gate."""
    m = _seed_young_candidate(tmp_path, monkeypatch, 'live-flip', cand_n=5)
    m.pool.llm_cfg['candidate_min_ratings'] = 10  # 5 ratings < 10 → stays pending

    m.evaluate_candidates(refresh=False)
    assert (m._candidates_dir / 'live-flip').exists(), 'high bar should leave the candidate pending'
    assert 'INCUMBENT_BODY' in (m._production_skills_dir / 'live-flip' / 'SKILL.md').read_text(encoding='utf-8')

    m.pool.llm_cfg['candidate_min_ratings'] = 3  # 5 >= 3 → gate decides → avg_cand 8.0 >= avg_prod 5.0 → promote
    m.evaluate_candidates(refresh=False)
    assert not (m._candidates_dir / 'live-flip').exists(), 'lowered bar should let the gate run'
    assert 'CANDIDATE_BODY' in (m._production_skills_dir / 'live-flip' / 'SKILL.md').read_text(encoding='utf-8')


# ── 2. Persist write/read symmetry (config_persist save -> load) ────────────────

_CANDIDATE_KEYS = ('candidate_min_ratings', 'candidate_eval_interval_seconds',
                   'candidate_max_pending_days', 'candidate_expiry_policy')


from agent_cascade.pool.config_persist import ConfigPersistMixin  # noqa: E402


class _PersistPool(ConfigPersistMixin):
    def __init__(self, path: Path, llm_cfg: dict):
        self.llm_cfg = llm_cfg
        self._pool_settings_path = path
        self.settings = SimpleNamespace(to_dict=lambda: {})
        self._settings_save_lock = threading.Lock()
        self._ui_disabled_tools_lock = threading.Lock()
        self._ui_disabled_tools = None
        self._ui_auto_load_skills_lock = threading.Lock()
        self._ui_auto_load_skills = None
        self._ui_delegator_workflow = {}
        self._ui_delegator_workflow_lock = threading.RLock()
        self._enable_async_shell_durable_registry = False
        self.auto_security = False
        self._enable_async_shell_console_window = False
        self.operation_manager = None


def test_candidate_keys_are_in_registry_derived_persist_set():
    """Write direction: every candidate key joins the registry-derived LLM_CFG_PERSIST_KEYS
    list that the save loop iterates, so each Save writes it (no per-key allowlist edit)."""
    from agent_cascade.settings_registry import LLM_CFG_PERSIST_KEYS

    for key in _CANDIDATE_KEYS:
        assert key in LLM_CFG_PERSIST_KEYS, f"{key} missing from LLM_CFG_PERSIST_KEYS (would never save)"


def test_persist_save_load_round_trip(tmp_path):
    """End-to-end: set valid in-range candidate values in llm_cfg, save through production
    code, reload in a FRESH host, and assert every value survives into the live llm_cfg."""
    path = tmp_path / 'pool_settings.json'
    saved = {
        'candidate_min_ratings': 9,
        'candidate_eval_interval_seconds': 120.0,
        'candidate_max_pending_days': 7.5,
        'candidate_expiry_policy': 'discard',
    }
    producer = _PersistPool(path, dict(saved))
    producer._save_pool_settings()
    assert path.exists(), 'save did not write the pool settings file'
    on_disk = json.loads(path.read_text(encoding='utf-8'))
    for key, val in saved.items():
        assert on_disk[key] == val, f"{key} not persisted to disk (write-direction break)"

    consumer = _PersistPool(path, {})
    consumer._load_pool_settings()
    assert consumer.llm_cfg['candidate_min_ratings'] == 9
    assert consumer.llm_cfg['candidate_eval_interval_seconds'] == 120.0
    assert consumer.llm_cfg['candidate_max_pending_days'] == 7.5
    assert consumer.llm_cfg['candidate_expiry_policy'] == 'discard'


def test_persist_load_clamps_and_normalizes_out_of_range(tmp_path):
    """Read-back defense in depth: out-of-range numeric values and an invalid expiry string
    written to disk are clamped/normalized on restore, byte-identical to the handler."""
    path = tmp_path / 'pool_settings.json'
    path.write_text(json.dumps({
        'candidate_min_ratings': 99,                 # hi 20
        'candidate_eval_interval_seconds': 2.0,      # lo 30.0
        'candidate_max_pending_days': 999.0,         # hi 365.0
        'candidate_expiry_policy': 'bogus',          # → promote
    }), encoding='utf-8')

    pool = _PersistPool(path, {})
    pool._load_pool_settings()
    assert pool.llm_cfg['candidate_min_ratings'] == 20
    assert pool.llm_cfg['candidate_eval_interval_seconds'] == 30.0
    assert pool.llm_cfg['candidate_max_pending_days'] == 365.0
    assert pool.llm_cfg['candidate_expiry_policy'] == 'promote'


def test_persist_load_unparseable_candidate_number_is_skipped(tmp_path):
    """An unparseable numeric candidate value is SKIPPED (key left unset) rather than
    swallowed to the default — matches the skill_score restore path; a missing key lets
    the consumer fall back to the module constant."""
    path = tmp_path / 'pool_settings.json'
    path.write_text(json.dumps({'candidate_min_ratings': 'not-a-number'}), encoding='utf-8')
    pool = _PersistPool(path, {})
    pool._load_pool_settings()
    assert 'candidate_min_ratings' not in pool.llm_cfg


# ── 3. Pure clamp / normalize helpers ───────────────────────────────────────────

def test_clamp_candidate_setting_bounds_and_default_on_garbage():
    from agent_cascade.settings import CANDIDATE_GATE_SETTINGS, clamp_candidate_setting

    grid = {
        'candidate_min_ratings': (1, 20),
        'candidate_eval_interval_seconds': (30.0, 3600.0),
        'candidate_max_pending_days': (0.0, 365.0),
    }
    for key, (lo, hi) in grid.items():
        default = CANDIDATE_GATE_SETTINGS[key]['default']
        # Clamp low / high.
        assert clamp_candidate_setting(key, lo - 1) == lo
        assert clamp_candidate_setting(key, hi + 1) == hi
        # In-range passthrough (cast to the declared type).
        mid = lo + (hi - lo) / 2 if isinstance(lo, float) else (lo + hi) // 2
        assert clamp_candidate_setting(key, mid) == CANDIDATE_GATE_SETTINGS[key]['type'](mid)
        # Unparseable / None → the spec default (clamped into range).
        for garbage in (None, 'abc', ''):
            assert clamp_candidate_setting(key, garbage) == CANDIDATE_GATE_SETTINGS[key]['type'](default)


def test_normalize_candidate_expiry_policy():
    from agent_cascade.settings import normalize_candidate_expiry_policy

    assert normalize_candidate_expiry_policy('discard') == 'discard'
    assert normalize_candidate_expiry_policy('PROMOTE') == 'promote'
    assert normalize_candidate_expiry_policy('  Discard  ') == 'discard'
    for bad in (None, '', 'nope', 5, True):
        assert normalize_candidate_expiry_policy(bad) == 'promote'


# ── 4. web_ui/index.html DOM placement ──────────────────────────────────────────

_FORMULA_IDS = [
    'setting-skill-score-q0', 'setting-skill-score-kq', 'setting-skill-score-nhalf',
    'setting-skill-score-ghalf', 'setting-skill-score-rflood', 'setting-skill-score-tau-turns',
    'setting-skill-score-dq', 'setting-skill-score-nmin',
]
_VISIBLE_GATE_IDS = ['setting-skill-fair-window-turns', 'setting-skill-max-evictions-per-pass']
_HIDDEN_WRAP_OPEN = '<div style="display:none">'


def _index_html_text() -> str:
    path = Path(__file__).resolve().parents[1] / 'web_ui' / 'index.html'
    return path.read_text(encoding='utf-8')


def _hidden_block_containing(text: str, anchor_id: str) -> str:
    """Return the substring spanned by the display:none wrapper that encloses ``anchor_id``.

    Walks back to the nearest ``<div style="display:none">`` before the anchor, then depth-
    matches <div>/</div> tags to find its close — robust to the other display:none blocks
    scattered through index.html."""
    q0 = text.index(anchor_id)
    start = text.rfind(_HIDDEN_WRAP_OPEN, 0, q0)
    assert start != -1, f'no display:none wrapper precedes {anchor_id}'

    depth = 0
    pos = start
    open_re = re.compile(r'<div\b')
    close_re = re.compile(r'</div>')
    while True:
        nxt_open = open_re.search(text, pos)
        nxt_close = close_re.search(text, pos)
        if nxt_open is not None and (nxt_close is None or nxt_open.start() < nxt_close.start()):
            depth += 1
            pos = nxt_open.end()
        else:
            assert nxt_close is not None, 'unbalanced div'
            depth -= 1
            pos = nxt_close.end()
            if depth == 0:
                return text[start:pos]


def test_formula_inputs_hidden_and_gate_inputs_visible():
    text = _index_html_text()
    hidden = _hidden_block_containing(text, 'id="setting-skill-score-q0"')

    for fid in _FORMULA_IDS:
        assert f'id="{fid}"' in hidden, f'formula input {fid} should be inside the display:none wrapper'
    for vid in _VISIBLE_GATE_IDS:
        assert f'id="{vid}"' in text, f'gate input {vid} is missing from index.html entirely'
        assert f'id="{vid}"' not in hidden, f'gate input {vid} must NOT be inside the display:none wrapper'


def test_candidate_gate_inputs_present_and_visible():
    """The 4 new candidate knobs exist in index.html and are NOT hidden."""
    text = _index_html_text()
    hidden = _hidden_block_containing(text, 'id="setting-skill-score-q0"')
    for cid in ('setting-candidate-min-ratings', 'setting-candidate-eval-interval-seconds',
                'setting-candidate-max-pending-days', 'setting-candidate-expiry-policy'):
        assert f'id="{cid}"' in text, f'{cid} missing'
        assert f'id="{cid}"' not in hidden, f'{cid} must be visible (outside the display:none wrapper)'


def test_candidate_keys_broadcast_and_excluded_from_llm():
    """The 4 candidate-gate keys must be broadcast to the UI (POOL_SETTINGS_TO_BROADCAST) yet
    excluded from LLM API payloads (NON_LLM_KEYS) — pins both constants.py wiring points."""
    for key in ('candidate_min_ratings', 'candidate_eval_interval_seconds',
                'candidate_max_pending_days', 'candidate_expiry_policy'):
        assert key in POOL_SETTINGS_TO_BROADCAST, f'{key} not broadcast to the UI'
        assert key in NON_LLM_KEYS, f'{key} must not leak to the LLM API'
