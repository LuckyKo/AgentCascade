"""BUG_0716 — hermetic tests for scripts/compare_prompt_constants.py.

Hermetic cases run the helper against tiny TEMP git repos built in tmp_path
(no dependency on live AgentCascade history). One final skipif-gated smoke
test runs the helper against the real BUG_0713 commit pair.

Fixture e2e files place ``_COMP_PREFIX`` INSIDE a function, matching the real
``tests/test_streaming_fullstack_e2e.py`` (function-local assign), so a
top-level-only AST scan in the helper would be caught here.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'compare_prompt_constants.py'
REPO_ROOT = Path(__file__).resolve().parent.parent

DNA_REL = 'agent_cascade/prompts/dna.py'
REG_REL = 'tests/test_dna_version_bump.py'
E2E_REL = 'tests/test_streaming_fullstack_e2e.py'

PIN_TEXT = 'Summarize the following conversation history.'


# ── fixture builders ──────────────────────────────────────────────────────

def dna_source(version='1.0.0', compression_body='Body old.', marker='C1',
               update_variant=True, hardcode_hash=None):
    """Minimal dna.py-shaped fixture with the REAL hash expression.

    Keeps: AVAILABLE_TOOLS/DEFERRED_TOOLS folds, UPPERCASE str constants,
    COMPRESSION_PROMPT starting with the pin text.
    """
    update = (
        "COMPRESSION_UPDATE_PROMPT = 'legacy update variant'\n"
        if update_variant else ''
    )
    hash_line = (
        f"PROMPT_HASH = {hardcode_hash!r}"
        if hardcode_hash is not None else 'PROMPT_HASH = _compute_prompt_hash()'
    )
    return f'''
import hashlib

AVAILABLE_TOOLS = ["alpha", "beta"]
DEFERRED_TOOLS = ["gamma"]

DNA_VERSION = {version!r}
COMPRESSION_PROMPT = "Summarize the following conversation history.\\n{compression_body}"
COMPRESSION_MARKER = {marker!r}
{update}
def _compute_prompt_hash():
    parts = [
        f'{{name}}={{globals()[name]}}'
        for name in globals()
        if name.isupper()
        and isinstance(globals()[name], str)
        and name != 'DNA_VERSION'
        and name != 'PROMPT_HASH'
    ]
    parts.append('AVAILABLE_TOOLS=' + ','.join(AVAILABLE_TOOLS))
    parts.append('DEFERRED_TOOLS=' + ','.join(DEFERRED_TOOLS))
    return hashlib.sha256('\\n'.join(sorted(parts)).encode('utf-8')).hexdigest()[:16]

{hash_line}
'''


def native_meta(src):
    """Exec the small trusted fixture source to read its native (version, hash)."""
    ns = {}
    exec(compile(src, '<fixture>', 'exec'), ns)
    return ns['DNA_VERSION'], ns['PROMPT_HASH']


def registry_source(pairs):
    body = ''.join(
        f"    ({k[0]!r}, {k[1]!r}): {v!r},\n" for k, v in pairs.items()
    )
    return f"_KNOWN_DNA_PAIRS = {{\n{body}}}\n"


def registry_source_raw(text):
    return text


def e2e_source(pin=PIN_TEXT, function_local=True):
    if pin is None:  # no _COMP_PREFIX assignment at all (exit-2 case)
        return 'def handler(request):\n    return request.text\n'
    if function_local:
        return (
            'def handler(request):\n'
            f"    _COMP_PREFIX = {pin!r}\n"
            '    return _COMP_PREFIX in request.text\n'
        )
    return f"_COMP_PREFIX = {pin!r}\n"


# ── temp git repo helpers ─────────────────────────────────────────────────

def _git(repo, *args):
    return subprocess.run(
        ['git', *args], cwd=str(repo), check=True, capture_output=True
    )


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / 'repo'
    r.mkdir()
    _git(r, 'init', '-q')
    _git(r, 'config', 'user.email', 'tester@example.com')
    _git(r, 'config', 'user.name', 'tester')
    _git(r, 'config', 'commit.gpgsign', 'false')
    return r


def commit_state(repo, dna, registry, e2e, extra_files=None):
    """Write one repo state, commit it, return the commit sha."""
    files = {DNA_REL: dna, REG_REL: registry, E2E_REL: e2e}
    files.update(extra_files or {})
    for rel, content in files.items():
        path = repo / Path(*rel.split('/'))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-q', '-m', 'state')
    return _git(repo, 'rev-parse', 'HEAD').stdout.decode('utf-8').strip()


def write_worktree(repo, dna):
    """Write dna.py UNCOMMITTED (the WORKTREE rev2 source); no git add/commit."""
    path = repo / Path(*DNA_REL.split('/'))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dna, encoding='utf-8')


def run_helper(*extra, rev1, rev2, repo):
    argv = [sys.executable, str(SCRIPT), rev1, rev2, '--repo', str(repo), *extra]
    return subprocess.run(
        argv, capture_output=True, text=True, encoding='utf-8', timeout=120
    )


# ── case 1: unchanged pair -> exit 0 ──────────────────────────────────────

def test_unchanged_pair_exit_0(repo):
    dna1 = dna_source()
    v, h = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v, h): 'v1'}), e2e_source())
    rev2 = commit_state(
        repo, dna1, registry_source({(v, h): 'v1'}), e2e_source(),
        extra_files={'README': 'unrelated change, dna untouched\n'},
    )
    assert rev1 != rev2
    proc = run_helper(rev1=rev1, rev2=rev2, repo=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'VERDICT: PIN_HASH_INTACT' in proc.stdout


def test_version_only_bump_with_pair_registered_exit_0(repo):
    dna1 = dna_source(version='1.0.0')
    v1, h = native_meta(dna1)
    dna2 = dna_source(version='1.0.1')
    v2, h2 = native_meta(dna2)
    assert h2 == h and v2 != v1  # pure re-label: hash identical
    rev1 = commit_state(repo, dna1, registry_source({(v1, h): 'v1'}), e2e_source())
    rev2 = commit_state(
        repo, dna2, registry_source({(v1, h): 'v1', (v2, h2): 'v2 re-label'}),
        e2e_source(),
    )
    proc = run_helper(rev1=rev1, rev2=rev2, repo=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'VERDICT: PIN_HASH_INTACT' in proc.stdout


# ── case 2: changed constant -> 1 unregistered / 0 registered ────────────

def test_changed_constant_unregistered_pair_exit_1(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    dna2 = dna_source(version='1.1.0', compression_body='Body NEW wording')
    v2, h2 = native_meta(dna2)
    assert h2 != h1
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    rev2 = commit_state(repo, dna2, registry_source({(v1, h1): 'v1'}), e2e_source())
    proc = run_helper(rev1=rev1, rev2=rev2, repo=repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'changed : COMPRESSION_PROMPT (hash-visible)' in proc.stdout
    assert "'Summarize the following conversation history." in proc.stdout
    assert 'REGISTRATION REQUIRED' in proc.stdout


def test_changed_constant_registered_pair_exit_0(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    dna2 = dna_source(version='1.1.0', compression_body='Body NEW wording')
    v2, h2 = native_meta(dna2)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    rev2 = commit_state(
        repo, dna2, registry_source({(v1, h1): 'v1', (v2, h2): 'v2'}), e2e_source()
    )
    proc = run_helper(rev1=rev1, rev2=rev2, repo=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'VERDICT: PIN_HASH_INTACT' in proc.stdout


# ── case 3: hash changed, version unchanged -> BUMP REQUIRED ─────────────

def test_hash_changed_version_unchanged_bump_required_exit_1(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    dna2 = dna_source(marker='C2')  # same version, content hash moves
    v2, h2 = native_meta(dna2)
    assert v2 == v1 and h2 != h1
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    rev2 = commit_state(repo, dna2, registry_source({(v1, h1): 'v1'}), e2e_source())
    proc = run_helper(rev1=rev1, rev2=rev2, repo=repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'BUMP REQUIRED: PROMPT_HASH changed but DNA_VERSION did not' in proc.stdout


# ── case 4: deleted symbol reporting + explicit expectations ──────────────

def test_removed_symbol_reported_and_expect_absent_exit_0(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    dna2 = dna_source(version='1.1.0', update_variant=False)
    v2, h2 = native_meta(dna2)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    rev2 = commit_state(
        repo, dna2, registry_source({(v1, h1): 'v1', (v2, h2): 'v2'}), e2e_source()
    )
    proc = run_helper(
        '--expect-absent', 'COMPRESSION_UPDATE_PROMPT',
        rev1=rev1, rev2=rev2, repo=repo,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'removed : COMPRESSION_UPDATE_PROMPT (hash-visible)' in proc.stdout
    # JSON view mirrors it (non-vacuous: the symbol is really gone in REV2)
    jproc = run_helper(
        '--json', rev1=rev1, rev2=rev2, repo=repo,
    )
    data = json.loads(jproc.stdout)
    assert data['symbols']['removed'] == ['COMPRESSION_UPDATE_PROMPT']
    assert data['symbols']['added'] == []


def test_expect_present_deleted_symbol_exit_1(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    dna2 = dna_source(version='1.1.0', update_variant=False)
    v2, h2 = native_meta(dna2)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    rev2 = commit_state(
        repo, dna2, registry_source({(v1, h1): 'v1', (v2, h2): 'v2'}), e2e_source()
    )
    proc = run_helper(
        '--symbols', 'COMPRESSION_UPDATE_PROMPT',
        rev1=rev1, rev2=rev2, repo=repo,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'VIOLATED' in proc.stdout
    assert 'SYMBOL_EXPECTATION_VIOLATED' in proc.stdout


# ── case 5: broken first-line pin -> 1 ────────────────────────────────────

def test_broken_first_line_pin_exit_1(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    dna2 = dna_source(version='1.1.0')
    dna2 = dna2.replace(
        '"Summarize the following conversation history.\\nBody old."',
        '"Totally different opening.\\nBody old."',
    )
    v2, h2 = native_meta(dna2)
    assert h2 != h1
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    rev2 = commit_state(
        repo, dna2, registry_source({(v1, h1): 'v1', (v2, h2): 'v2'}), e2e_source()
    )
    # Registry is fully updated: the ONLY failure left must be the pin.
    proc = run_helper(rev1=rev1, rev2=rev2, repo=repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert 'first line changed' in proc.stdout
    assert 'PREFIX_PIN_BROKEN' in proc.stdout
    assert 'REGISTRATION REQUIRED' not in proc.stdout  # pin is the only issue


# ── case 6: exit-2 runtime paths ──────────────────────────────────────────

def test_unknown_revision_exit_2(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    proc = run_helper(rev1=rev1, rev2='deadbeefdeadbeefdeadbeef', repo=repo)
    assert proc.returncode == 2
    assert 'ERROR' in proc.stderr


def test_nonliteral_registry_exit_2(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(
        repo, dna1,
        registry_source_raw('_KNOWN_DNA_PAIRS = some_call(1, 2)\n'),
        e2e_source(),
    )
    proc = run_helper(rev1=rev1, rev2=rev1, repo=repo)
    assert proc.returncode == 2
    assert 'not a literal' in proc.stderr


def test_corrupt_registry_syntax_exit_2(repo):
    """Corrupt committed blob (ast.parse SyntaxError) must exit 2, never 1.

    Guards the broad crash handler in main(): a crash class other than
    HelperError used to escape as a traceback with exit 1, colliding with
    EXIT_DRIFT's meaning.
    """
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(
        repo, dna1,
        registry_source_raw('_KNOWN_DNA_PAIRS = {\n'),  # unterminated brace
        e2e_source(),
    )
    proc = run_helper(rev1=rev1, rev2=rev1, repo=repo)
    assert proc.returncode == 2
    assert 'unexpected failure' in proc.stderr


def test_missing_pin_assignment_exit_2(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source(pin=None))
    proc = run_helper(rev1=rev1, rev2=rev1, repo=repo)
    assert proc.returncode == 2
    assert '_COMP_PREFIX' in proc.stderr


def test_native_hash_mismatch_exit_2(repo):
    """Native PROMPT_HASH hardcoded wrong: recompute!=native must exit 2.

    Non-vacuous proof: the same fixture shape with the CORRECT native hash
    (any test above) exits 0/1, never 2 — the guard fires only on mismatch.
    """
    dna1 = dna_source(hardcode_hash='deadbeefdeadbeef')
    rev1 = commit_state(
        repo, dna1, registry_source({('1.0.0', 'deadbeefdeadbeef'): 'wrong'}),
        e2e_source(),
    )
    proc = run_helper(rev1=rev1, rev2=rev1, repo=repo)
    assert proc.returncode == 2
    assert 'recompute' in proc.stderr and '!= native PROMPT_HASH' in proc.stderr


def test_top_level_pin_also_works(repo):
    """Non-vacuity for function-local handling: both pin shapes are accepted."""
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(
        repo, dna1, registry_source({(v1, h1): 'v1'}),
        e2e_source(function_local=False),
    )
    proc = run_helper(rev1=rev1, rev2=rev1, repo=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ── case 7: WORKTREE sentinel for rev2 (BUG_0748, WISH_0023) ──────────────

def test_worktree_hash_invisible_edit_exit_0(repo):
    """Uncommitted TOOL_METADATA (dict) edit: hash intact, exit 0.

    Non-vacuity: TOOL_METADATA appears only in the uncommitted file, so
    JSON ``symbols.added`` proves the worktree source was read (a committed
    REV2 would not contain it). Old code would ``git show WORKTREE:...``
    and exit 2.
    """
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    write_worktree(repo, dna1 + "\nTOOL_METADATA = {'alpha': 'hash-invisible text'}\n")
    proc = run_helper('--json', rev1=rev1, rev2='WORKTREE', repo=repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data['rev2']['rev'] == 'WORKTREE'
    assert data['rev1']['recomputed_hash'] == data['rev2']['recomputed_hash'] == h1
    assert data['reconciliation']['hash_delta'] is False
    assert data['symbols']['added'] == ['TOOL_METADATA']
    assert data['verdict'] == 'PIN_HASH_INTACT'


def test_worktree_hash_visible_edit_exit_1(repo):
    """Uncommitted prompt-string edit: hash drifts, exit 1 (BUMP REQUIRED).

    Non-vacuity/red-on-old-code: old code ran ``git show WORKTREE:...``,
    which fails (unknown revision) -> exit 2, not 1; and the JSON hash
    assertions below would fail against the committed source alone.
    """
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    dna_dirty = dna_source(compression_body='Body NEW uncommitted wording')
    v2, h2 = native_meta(dna_dirty)
    assert v2 == v1 and h2 != h1  # hash moves, version does not
    write_worktree(repo, dna_dirty)
    proc = run_helper('--json', rev1=rev1, rev2='WORKTREE', repo=repo)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data['rev2']['recomputed_hash'] == h2 != h1
    assert data['reconciliation']['hash_delta'] is True
    assert 'BUMP REQUIRED: PROMPT_HASH changed but DNA_VERSION did not' in data['problems']
    assert data['verdict'] == 'BUMP_REQUIRED'


def test_worktree_rev1_exit_2(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    proc = run_helper(rev1='WORKTREE', rev2=rev1, repo=repo)
    assert proc.returncode == 2
    assert 'WORKTREE' in proc.stderr


def test_worktree_missing_file_exit_2(repo):
    dna1 = dna_source()
    v1, h1 = native_meta(dna1)
    rev1 = commit_state(repo, dna1, registry_source({(v1, h1): 'v1'}), e2e_source())
    (repo / Path(*DNA_REL.split('/'))).unlink()  # committed, but absent on disk
    proc = run_helper(rev1=rev1, rev2='WORKTREE', repo=repo)
    assert proc.returncode == 2
    assert 'worktree' in proc.stderr.lower() and DNA_REL in proc.stderr


# ── live smoke: real BUG_0713 pair (skipif when pair absent) ──────────────

BUG0713_REV1 = '03d16f96'
BUG0713_REV2 = '97d436a3'
DELETED = (
    'COMPRESSION_UPDATE_PROMPT,SELF_COMPRESS_UPDATE_PROMPT,'
    'compression_summary_update_reconciliation'
)


def _rev_exists(rev):
    proc = subprocess.run(
        ['git', 'cat-file', '-e', f"{rev}^{{commit}}"],
        cwd=str(REPO_ROOT), capture_output=True,
    )
    return proc.returncode == 0


@pytest.mark.skipif(
    not (_rev_exists(BUG0713_REV1) and _rev_exists(BUG0713_REV2)),
    reason='BUG_0713 commit pair not reachable in this clone',
)
def test_live_bug0713_pair_smoke():
    proc = run_helper(
        '--json', '--expect-absent', DELETED,
        rev1=BUG0713_REV1, rev2=BUG0713_REV2, repo=REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data['rev1']['recomputed_hash'] == 'f506f46a01ed1082'
    assert data['rev2']['recomputed_hash'] == 'c4694083d8dc11e1'
    # recompute == native for both revisions (hash-fn fidelity)
    assert data['rev1']['native_hash'] == data['rev1']['recomputed_hash']
    assert data['rev2']['native_hash'] == data['rev2']['recomputed_hash']
    # prefix pin survived
    assert data['pin']['survived'] is True
    assert data['pin']['rev2_matches_pin'] is True
    # deleted-symbol flip
    for sym in DELETED.split(','):
        assert sym in data['symbols']['removed']
    assert data['symbols']['violations'] == []
    assert data['verdict'] == 'PIN_HASH_INTACT'
