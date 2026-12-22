"""BUG_0683: review_scope_triage helper — real temp git repos."""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
import review_scope_triage as rst


def _git(repo, *args):
    subprocess.run(['git', '-C', repo, *args], check=True,
                   capture_output=True, text=True)


@pytest.fixture()
def repo(tmp_path):
    if not shutil.which('git'):
        pytest.skip('host git not on PATH')
    root = str(tmp_path / 'repo')
    os.makedirs(root)
    _git(root, 'init', '-q')
    _git(root, 'config', 'user.email', 't@example.com')
    _git(root, 'config', 'user.name', 'T')
    with open(os.path.join(root, '.gitignore'), 'w') as f:
        f.write('ignored_dir/\n*.log\n')
    with open(os.path.join(root, 'tracked.txt'), 'w') as f:
        f.write('v1\n')
    with open(os.path.join(root, 'clean.txt'), 'w') as f:
        f.write('clean\n')
    _git(root, 'add', '.')
    _git(root, 'commit', '-qm', 'init')
    # tracked-modified
    with open(os.path.join(root, 'tracked.txt'), 'w') as f:
        f.write('v2\n')
    # untracked (not ignored)
    with open(os.path.join(root, 'new.txt'), 'w') as f:
        f.write('new\n')
    # gitignored-untracked (directory rule)
    os.makedirs(os.path.join(root, 'ignored_dir'))
    with open(os.path.join(root, 'ignored_dir', 'x.txt'), 'w') as f:
        f.write('ignored\n')
    # gitignored-untracked (pattern rule)
    with open(os.path.join(root, 'app.log'), 'w') as f:
        f.write('log\n')
    return root


def test_classifies_all_five_states(repo):
    report = rst.triage(repo, ['tracked.txt', 'clean.txt', 'new.txt',
                               'ignored_dir/x.txt', 'app.log', 'missing.txt'])
    r = report['results']
    assert r['tracked.txt']['classification'] == 'tracked-modified'
    assert r['clean.txt']['classification'] == 'tracked-unmodified'
    assert r['new.txt']['classification'] == 'untracked'
    assert r['ignored_dir/x.txt']['classification'] == 'gitignored-untracked'
    assert 'ignored_dir/' in r['ignored_dir/x.txt']['ignore_rule']
    assert r['app.log']['classification'] == 'gitignored-untracked'
    assert '*.log' in r['app.log']['ignore_rule']
    assert r['missing.txt']['classification'] == 'absent'
    assert report['outside_claim'] == []


def test_outside_claim_flags_tracked_modified(repo):
    report = rst.triage(repo, ['clean.txt'])
    assert report['outside_claim'] == ['tracked.txt']


def test_tracked_modified_in_claim_is_not_outside(repo):
    report = rst.triage(repo, ['tracked.txt', 'clean.txt'])
    assert report['outside_claim'] == []


def test_staged_new_file_is_tracked_modified(repo):
    _git(repo, 'add', 'new.txt')
    report = rst.triage(repo, ['new.txt'])
    assert report['results']['new.txt']['classification'] == 'tracked-modified'


def test_windows_separators_and_dot_slash_normalized(repo):
    report = rst.triage(repo, ['./tracked.txt', 'clean.txt'])
    assert 'tracked.txt' in report['results']
    assert report['results']['tracked.txt']['classification'] == 'tracked-modified'


def test_untracked_only_claim_does_not_crash(repo):
    """F1: check-ignore rc=1 (no matches) is normal, not an error."""
    report = rst.triage(repo, ['new.txt'])
    assert report['results']['new.txt']['classification'] == 'untracked'
    assert report['outside_claim'] == ['tracked.txt']


def test_dot_paths_not_mangled(repo):
    """F2: '.gitignore' and dot-dir files keep their leading dot."""
    with open(os.path.join(repo, '.dotdir_file'), 'w') as f:
        f.write('dot\n')
    _git(repo, 'add', '.dotdir_file')
    _git(repo, 'commit', '-qm', 'dot file')
    with open(os.path.join(repo, '.dotdir_file'), 'w') as f:
        f.write('dot v2\n')
    report = rst.triage(repo, ['.gitignore', '.dotdir_file'])
    assert report['results']['.gitignore']['classification'] == 'tracked-unmodified'
    assert report['results']['.dotdir_file']['classification'] == 'tracked-modified'
    assert report['outside_claim'] == ['tracked.txt']


def test_ignore_rule_exact_format(repo):
    """F3: ignore_rule is source:lineno:pattern, not the bare pattern."""
    report = rst.triage(repo, ['ignored_dir/x.txt', 'app.log'])
    assert report['results']['ignored_dir/x.txt']['ignore_rule'] == '.gitignore:1:ignored_dir/'
    assert report['results']['app.log']['ignore_rule'] == '.gitignore:2:*.log'


def test_repo_may_be_subdirectory(repo):
    """F4: queries root at --show-toplevel; subdir claims are root-relative."""
    os.makedirs(os.path.join(repo, 'sub'))
    with open(os.path.join(repo, 'sub', 'f.txt'), 'w') as f:
        f.write('sub\n')
    _git(repo, 'add', 'sub/f.txt')
    _git(repo, 'commit', '-qm', 'sub file')
    with open(os.path.join(repo, 'sub', 'f.txt'), 'w') as f:
        f.write('sub v2\n')
    report = rst.triage(os.path.join(repo, 'sub'), ['sub/f.txt', 'tracked.txt'])
    assert report['results']['sub/f.txt']['classification'] == 'tracked-modified'
    assert report['outside_claim'] == []


def test_rename_reports_new_path_only(repo):
    """F5: rename -z emits new then original; original must not leak."""
    _git(repo, 'mv', 'clean.txt', 'renamed.txt')
    report = rst.triage(repo, ['renamed.txt'])
    assert report['results']['renamed.txt']['classification'] == 'tracked-modified'
    assert 'clean.txt' not in report['outside_claim']


def test_main_exit_code_and_output(repo, capsys):
    rc = rst.main(['review_scope_triage.py', repo, 'clean.txt'])
    assert rc == 1  # tracked.txt outside the claim
    out = capsys.readouterr().out
    assert 'clean.txt: tracked-unmodified' in out
    assert 'OUTSIDE_CLAIM: tracked.txt' in out

    rc = rst.main(['review_scope_triage.py', repo, 'tracked.txt', 'clean.txt'])
    assert rc == 0
