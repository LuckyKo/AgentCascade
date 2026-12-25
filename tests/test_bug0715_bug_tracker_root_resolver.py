"""BUG_0715: bug_tracker_root_resolver — hermetic temp-dir tests.

Logic tests use temp tracker roots only (never the live trackers). Git state is
covered three ways: monkeypatched ``_git`` (fast, deterministic), ONE real
``git init`` repo (proves the batched ``check-ignore -v -z --stdin`` parsing is
non-vacuous — the ignore-after-commit split), and a monkeypatched-timeout path.
The last test is a skippable live guard against root-set drift.
"""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
import bug_tracker_root_resolver as btr


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def make_tracker(tmp, name, spec):
    """Create <tmp>/<name>/.bug_tracker populated from `spec`.

    `spec` maps tracker-root-relative POSIX paths ('BUG_0710_x.md',
    'fixed/BUG_0711_y.md', 'nicotohave/WISH_0007_z.md') to content. Returns the
    root path (the dir whose direct child is .bug_tracker).
    """
    root = tmp / name
    tracker = root / '.bug_tracker'
    for rel, content in spec.items():
        p = tracker / rel.replace('/', os.sep)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
    return root


class FakeResult:
    """Stand-in for subprocess.CompletedProcess for monkeypatched _git."""
    def __init__(self, returncode, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def run_main(argv):
    """Invoke btr.main with a synthetic argv; returns (exit_code, stdout)."""
    import io
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        rc = btr.main(['bug_tracker_root_resolver.py'] + argv)
    finally:
        sys.stdout = old
    return rc, buf.getvalue()


# --------------------------------------------------------------------------
# 1. present-open, both roots
# --------------------------------------------------------------------------

def test_present_open_both_roots(tmp_path):
    a = make_tracker(tmp_path, 'A', {'BUG_0710_x.md': 'open A'})
    b = make_tracker(tmp_path, 'B', {'BUG_0710_y.md': 'open B'})
    report = btr.resolve('BUG_0710', [str(a), str(b)])
    paths = {r['path'] for r in report['roots']}
    assert paths == {str(a), str(b)}
    assert report['found'] is True
    for r in report['roots']:
        assert len(r['matches']) == 1
        assert r['matches'][0]['lane'] == 'OPEN'


# --------------------------------------------------------------------------
# 2. fixed vs open, same ID, different roots
# --------------------------------------------------------------------------

def test_fixed_vs_open_same_id(tmp_path):
    a = make_tracker(tmp_path, 'A', {'BUG_0711_x.md': 'open'})
    b = make_tracker(tmp_path, 'B', {'fixed/BUG_0711_y.md': 'fixed'})
    report = btr.resolve('BUG_0711', [str(a), str(b)])
    lanes = {r['path']: r['matches'][0]['lane'] for r in report['roots']}
    assert lanes[str(a)] == 'OPEN'
    assert lanes[str(b)] == 'FIXED'


# --------------------------------------------------------------------------
# 3. missing id -> exit 1
# --------------------------------------------------------------------------

def test_missing_id_exit_1(tmp_path):
    a = make_tracker(tmp_path, 'A', {'BUG_0710_x.md': 'x'})
    rc, out = run_main(['BUG_9999', '--roots', str(a)])
    assert rc == 1
    assert 'not present in any discovered root' in out


# --------------------------------------------------------------------------
# 4. WISH in nicetohave -> WISH lane
# --------------------------------------------------------------------------

def test_wish_in_nicetohave(tmp_path):
    a = make_tracker(tmp_path, 'A', {'nicetohave/WISH_0011-x.md': 'wish'})
    report = btr.resolve('WISH_0011', [str(a)])
    assert report['roots'][0]['matches'][0]['lane'] == 'WISH'


# --------------------------------------------------------------------------
# 5. collision safety (BUG_0710 vs BUG_07100)
# --------------------------------------------------------------------------

def test_collision_safety_unit():
    n = btr.normalize_id
    assert btr.matches('BUG_07100_foo', n('BUG_0710')) is False
    assert btr.matches('BUG_0710_periodic', n('BUG_0710')) is True
    assert btr.matches('WISH_00111-x', n('WISH_0011')) is False
    assert btr.matches('WISH_0011-x', n('WISH_0011')) is True
    assert btr.matches('BUG_0710', n('bug_0710')) is True


def test_collision_safety_e2e(tmp_path):
    a = make_tracker(tmp_path, 'A', {'BUG_07100_x.md': 'collider'})
    rc, _ = run_main(['BUG_0710', '--roots', str(a)])
    assert rc == 1  # BUG_0710 must NOT match BUG_07100_x


# --------------------------------------------------------------------------
# 6. typo / unknown lane reported, not dropped
# --------------------------------------------------------------------------

def test_typo_lane(tmp_path):
    a = make_tracker(tmp_path, 'A', {'nicotohave/WISH_0007_x.md': 'typo lane'})
    report = btr.resolve('WISH_0007', [str(a)])
    assert report['roots'][0]['matches'][0]['lane'] == 'OTHER/nicotohave'


# --------------------------------------------------------------------------
# 7. cross-root same number, different item -> both reported
# --------------------------------------------------------------------------

def test_cross_root_wish_0007(tmp_path):
    a = make_tracker(tmp_path, 'A', {'nicetohave/WISH_0007_first.md': 'a'})
    b = make_tracker(tmp_path, 'B', {'nicetohave/WISH_0007_second.md': 'b'})
    report = btr.resolve('WISH_0007', [str(a), str(b)])
    relpaths = {r['path']: r['matches'][0]['relpath'] for r in report['roots']}
    assert relpaths[str(a)] != relpaths[str(b)]
    assert all(len(r['matches']) == 1 for r in report['roots'])


# --------------------------------------------------------------------------
# 8. no-arg per-root counts (buckets) + git column present
# --------------------------------------------------------------------------

def test_noarg_counts(tmp_path):
    a = make_tracker(tmp_path, 'A', {
        'README.txt': 'not a ticket',           # skipped by ticket filter
        'BUG_0701_a.md': 'open',
        'BUG_0702_b.md': 'open',
        'fixed/BUG_0700_c.md': 'fixed',
        'nicetohave/WISH_0005_d.md': 'wish',
        'nicotohave/WISH_0006_e.md': 'typo/other',
        'deferred/BUG_0699_f.md': 'deferred->other',
    })
    rc, out = run_main(['--roots', str(a)])
    assert rc == 0
    # open=2 fixed=1 wish=1 other=2 (nicotohave typo + deferred)
    assert 'open=2 fixed=1 wish=1 other=2' in out
    assert 'git: n/a (no git repo)' in out  # tmp root has no .git


# --------------------------------------------------------------------------
# 9. non-git root -> 'n/a (no git repo)', no traceback
# --------------------------------------------------------------------------

def test_non_git_root(tmp_path):
    a = make_tracker(tmp_path, 'A', {'BUG_0700_x.md': 'x'})
    # A real temp dir is not a git work tree -> ls-files rc 128 -> n/a.
    gs = btr.git_state(str(a))
    assert gs['state'].startswith('n/a')


# --------------------------------------------------------------------------
# 10. git states via monkeypatched _git
# --------------------------------------------------------------------------

def test_git_state_ignored(monkeypatch, tmp_path):
    make_tracker(tmp_path, 'A', {'BUG_0001_x.md': 'x'})
    child = '.bug_tracker/BUG_0001_x.md'

    def fake_git(repo, args, input_data=None):
        cmd = args[0]
        if cmd == 'ls-files':
            return FakeResult(0, '')                       # nothing tracked
        if cmd == 'check-ignore':
            payload = '\0'.join(['.gitignore', '10', '.bug_tracker/', child]) + '\0'
            return FakeResult(0, payload)
        raise AssertionError('unexpected git call: ' + repr(args))

    monkeypatch.setattr(btr, '_git', fake_git)
    gs = btr.git_state(str(tmp_path / 'A'))
    assert gs['state'] == 'ignored'
    assert gs['ignore_rules'][child] == '.gitignore:10:.bug_tracker/'


def test_git_state_untracked(monkeypatch, tmp_path):
    make_tracker(tmp_path, 'A', {'BUG_0002_x.md': 'x'})

    def fake_git(repo, args, input_data=None):
        cmd = args[0]
        if cmd == 'ls-files':
            return FakeResult(0, '')
        if cmd == 'check-ignore':
            return FakeResult(1, '')                       # no matches (rc 1 = normal)
        raise AssertionError('unexpected git call: ' + repr(args))

    monkeypatch.setattr(btr, '_git', fake_git)
    gs = btr.git_state(str(tmp_path / 'A'))
    assert gs['state'] == 'untracked'


# --------------------------------------------------------------------------
# 10b. ONE real git repo: ignore-after-commit split (non-vacuous parsing)
# --------------------------------------------------------------------------

@pytest.fixture()
def git_repo(tmp_path):
    if not shutil.which('git'):
        pytest.skip('host git not on PATH')
    root = tmp_path / 'repo'
    root.mkdir()
    def git(*args):
        subprocess.run(['git', '-C', str(root), *args], check=True,
                       capture_output=True, text=True)
    git('init', '-q')
    git('config', 'user.email', 't@example.com')
    git('config', 'user.name', 'T')
    tracker = root / '.bug_tracker'
    tracker.mkdir()
    # committed file that survives an ignore rule (ignore-after-commit trap)
    (tracker / 'README.txt').write_text('committed\n', encoding='utf-8')
    # ignore rule that would hide everything else under the tracker
    (root / '.gitignore').write_text('.bug_tracker/*\n', encoding='utf-8')
    git('add', '.gitignore')
    git('commit', '-qm', 'gitignore')
    git('add', '-f', '.bug_tracker/README.txt')           # track past the ignore
    git('commit', '-qm', 'track readme')
    # untracked AND ignored ticket: its ONLY signal is check-ignore
    (tracker / 'BUG_0001_open.md').write_text('ignored ticket\n', encoding='utf-8')
    return str(root)


def test_real_git_ignore_after_commit_split(git_repo):
    gs = btr.git_state(git_repo)
    # README committed -> aggregate is 'tracked', not 'ignored' despite the rule.
    assert gs['state'] == 'tracked'
    assert '.bug_tracker/README.txt' in gs['tracked']
    assert btr.per_file_git('.bug_tracker/README.txt', gs['tracked'], gs['ignore_rules']) == 'tracked'
    # BUG_0001 is untracked-but-ignored: this assertion flips to 'untracked' if
    # the batched check-ignore -v -z --stdin parsing is stubbed out (non-vacuity).
    assert btr.per_file_git('.bug_tracker/BUG_0001_open.md', gs['tracked'], gs['ignore_rules']) == 'gitignored'


# --------------------------------------------------------------------------
# 11. timeout degrade -> 'unknown', still found, exit 0
# --------------------------------------------------------------------------

def test_timeout_degrade(monkeypatch, tmp_path):
    a = make_tracker(tmp_path, 'A', {'BUG_0700_x.md': 'x'})

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd='git', timeout=3)

    monkeypatch.setattr(btr.subprocess, 'run', raise_timeout)
    assert btr.git_state(str(a))['state'] == 'unknown'
    rc, out = run_main(['BUG_0700', '--roots', str(a)])
    assert rc == 0
    assert 'git: unknown' in out


# --------------------------------------------------------------------------
# Reviewer nits: honest per-file git in non-git roots, and int-free bare IDs
# --------------------------------------------------------------------------

def test_per_file_git_honest_in_non_git_root(tmp_path):
    """A match in a non-git root reports the root's n/a state, not 'untracked'.

    Discriminating: without the root_git_unresolved guard, per_file_git returns
    'untracked' (tracked/rules are empty), which would fail this assertion.
    """
    a = make_tracker(tmp_path, 'A', {'BUG_0700_x.md': 'x'})
    report = btr.resolve('BUG_0700', [str(a)])
    match = report['roots'][0]['matches'][0]
    assert report['roots'][0]['git_state'].startswith('n/a')
    assert match['git'] == 'n/a (no git repo)'


def test_huge_bare_id_is_clean_miss_not_error(tmp_path):
    """An absurdly long numeric ID degrades to exit 1, never ValueError/exit 2.

    Discriminating: the prior int(s) raised on >4300 digits -> exit 2. Now the
    matcher is int-free, so it is simply not found -> exit 1.
    """
    huge = '0' * 5000  # crosses CPython's 4300-digit int-str conversion limit
    assert btr.normalize_id(huge) == ('bare', '0')
    # No exception on a huge bare query, and it does not match a real ticket.
    assert btr.matches('BUG_0710_x', btr.normalize_id(huge)) is False
    a = make_tracker(tmp_path, 'A', {'BUG_0710_x.md': 'x'})
    rc, _ = run_main([huge, '--roots', str(a)])
    assert rc == 1

# --------------------------------------------------------------------------
# matcher / lane unit coverage (plan §4 examples)
# --------------------------------------------------------------------------

@pytest.mark.parametrize('stem,q,expected', [
    ('BUG_0710_periodic', 'BUG_0710', True),
    ('BUG_07100_foo', 'BUG_0710', False),
    ('WISH_0011-x', 'WISH_0011', True),
    ('WISH_00111-x', 'WISH_0011', False),
    ('BUG_0660_x', '0660', True),
    ('WISH_0660_x', '0660', True),
    ('0660_muse', '0660', False),
    ('BUG_0660', '0660', True),
    ('BUG_06600_x', '0660', False),
])
def test_matcher_examples(stem, q, expected):
    assert btr.matches(stem, btr.normalize_id(q)) is expected


@pytest.mark.parametrize('inner,expected', [
    ('BUG_0715_x.md', 'OPEN'),
    ('fixed/BUG_0711_x.md', 'FIXED'),
    ('nicetohave/WISH_0011-x.md', 'WISH'),
    ('nicotohave/WISH_0007_x.md', 'OTHER/nicotohave'),
    ('deferred/BUG_0500_x.md', 'DEFERRED'),
    ('wontdo/BUG_0400_x.md', 'WONTDO'),
    ('nicetohave/done/WISH_0001.md', 'WISH'),
])
def test_lane_examples(inner, expected):
    assert btr.lane_of_inner_rel(inner) == expected


# --------------------------------------------------------------------------
# 12. live read-only guard against root-set drift (opt-in, skipped by default)
# --------------------------------------------------------------------------

@pytest.mark.skipif(os.environ.get('BUG_TRACKER_LIVE') != '1',
                    reason='live root-set guard; set BUG_TRACKER_LIVE=1 to run')
def test_live_root_set_guard():
    roots = btr.discover_tracker_roots()
    names = {os.path.basename(r.rstrip('\\/')) for r in roots}
    # The two roots this deployment is known to host trackers; guards the
    # root-derivation against settings.py / pool_settings.json schema drift.
    assert 'AgentWorkspace' in names
    assert 'AgentCascade' in names
    by_name = {os.path.basename(r.rstrip('\\/')): r for r in roots}
    assert btr.git_state(by_name['AgentWorkspace'])['state'].startswith('n/a')
    assert btr.git_state(by_name['AgentCascade'])['state'] == 'ignored'
