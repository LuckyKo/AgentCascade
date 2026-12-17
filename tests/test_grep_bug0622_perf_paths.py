"""BUG_0622: grep diagnostic walks and ignore resolution must not pay per-file overhead.

The over-cap / large-file diagnostic walks only need ignore rules for files that survive
the size cut (a sub-cap file can never be reported or header-scanned), and zero-match line
greps share one IgnoreResolver between the ignore probe and the large-file scan. The
path-free ``IgnoreResolver.is_ignored_rel`` must match the ``Path``-based API.
"""

import fnmatch
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_cascade.operation_manager import OperationManager
from agent_cascade.operation_manager import grep as grep_mod
from agent_cascade.operation_manager import grep_ignore as gi_mod
from agent_cascade.operation_manager.grep_ignore import (
    DEFAULT_IGNORED_DIRS,
    IgnoreResolver,
    _is_default_ignored_part,
)

PAYLOAD = b'x' * (2 * 1024 * 1024)


def _make_om(root: Path) -> OperationManager:
    return OperationManager(base_dir=str(root))


def _patch_cap():
    """Shrink the cap to 1 MB so a 2 MB fixture is over-size."""
    return patch.multiple('agent_cascade.settings',
                          GREP_MAX_FILE_SIZE_MB=1,
                          GREP_LARGE_FILE_HEAD_KB=64,
                          GREP_LARGE_FILE_SCAN_LIMIT=50,
                          GREP_LARGE_FILE_SCAN_BUDGET_S=5.0)


def _spy_ignored_rels():
    real = IgnoreResolver.is_ignored_rel
    seen: list = []

    def _spy(self, rel, *, is_dir):
        seen.append(rel)
        return real(self, rel, is_dir=is_dir)

    return seen, _spy


class TestLargeOnlyWalk:
    def test_scan_large_files_skips_ignore_check_for_sub_cap_files(self, tmp_path):
        (tmp_path / '.ignore').write_text('ignored_dir/\n', encoding='utf-8')
        (tmp_path / 'ignored_dir').mkdir()
        (tmp_path / 'ignored_dir' / 'big_ignored.bin').write_bytes(b'x' * (2 * 1024 * 1024))
        (tmp_path / 'big.bin').write_bytes(PAYLOAD)
        (tmp_path / 'small.txt').write_text('needle\n', encoding='utf-8')
        om = _make_om(tmp_path)

        seen, spy = _spy_ignored_rels()
        with _patch_cap(), patch.object(IgnoreResolver, 'is_ignored_rel', spy):
            report = om._scan_large_files(tmp_path, '*', '', 'needle', head_scan=False)

        # The over-cap file is reported, the ignored over-cap directory is pruned, and the
        # sub-cap candidate never reached the ignore resolver.
        assert report['large_files'] == 1
        assert report['total_bytes'] >= 2 * 1024 * 1024
        assert 'small.txt' not in seen
        assert 'big.bin' in seen
        assert 'ignored_dir/big_ignored.bin' not in seen

    def test_over_cap_walk_skips_ignore_check_for_sub_cap_files(self, tmp_path):
        (tmp_path / '.ignore').write_text('ignored_dir/\n', encoding='utf-8')
        (tmp_path / 'ignored_dir').mkdir()
        (tmp_path / 'ignored_dir' / 'big_ignored.bin').write_bytes(b'x' * (2 * 1024 * 1024))
        (tmp_path / 'big.bin').write_bytes(PAYLOAD)
        (tmp_path / 'small.txt').write_text('needle\n', encoding='utf-8')
        om = _make_om(tmp_path)
        resolver = IgnoreResolver(tmp_path)

        seen, spy = _spy_ignored_rels()
        with patch.object(IgnoreResolver, 'is_ignored_rel', spy):
            count, paths, truncated = om._over_cap_rel_paths(
                tmp_path, '*', '', True, 1024 * 1024,
                time.monotonic() + 5.0, resolver=resolver)

        assert (count, paths, truncated) == (1, ['big.bin'], False)
        assert 'small.txt' not in seen
        assert 'big.bin' in seen
        assert 'ignored_dir/big_ignored.bin' not in seen


class TestSharedResolver:
    def test_zero_match_line_grep_queries_git_index_once(self, tmp_path):
        # Bare .git anchor makes .gitignore active without requiring a real git checkout.
        (tmp_path / '.git').mkdir()
        (tmp_path / '.git' / 'HEAD').write_text('ref: refs/heads/main', encoding='utf-8')
        (tmp_path / '.gitignore').write_text('ignored_dir/\n', encoding='utf-8')
        (tmp_path / 'ignored_dir').mkdir()
        (tmp_path / 'ignored_dir' / 'secret.txt').write_text('needle\n', encoding='utf-8')
        (tmp_path / 'visible.txt').write_text('nothing\n', encoding='utf-8')
        om = _make_om(tmp_path)

        real_run = gi_mod.subprocess.run
        ls_calls: list = []

        def _spy_run(cmd, *a, **k):
            if cmd[:3] == ['git', 'ls-files', '-z']:
                ls_calls.append(cmd)
            return real_run(cmd, *a, **k)

        with patch.object(gi_mod.subprocess, 'run', _spy_run):
            out = om.grep('needle', '.', include='*.txt')

        assert out.startswith('No matches found'), out
        assert 'skipped by ignore rules' in out, out
        assert len(ls_calls) == 1, f'expected one git ls-files query, got {len(ls_calls)}'


class TestPathFreeIgnoreResolver:
    def test_is_ignored_rel_matches_path_api(self, tmp_path):
        root = tmp_path
        (root / '.ignore').write_text('*.log\nignored_dir/\n', encoding='utf-8')
        (root / 'sub').mkdir()
        (root / 'sub' / '.ignore').write_text('secret.txt\n', encoding='utf-8')
        (root / 'ignored_dir').mkdir()
        (root / 'sub' / 'secret.txt').write_text('x\n', encoding='utf-8')
        (root / 'a.log').write_text('x\n', encoding='utf-8')
        (root / 'sub' / 'ok.txt').write_text('x\n', encoding='utf-8')
        resolver = IgnoreResolver(root)

        for rel, is_dir in [('a.log', False), ('sub/ok.txt', False),
                            ('sub/secret.txt', False), ('ignored_dir', True),
                            ('ignored_dir/x.txt', False), ('sub', True)]:
            assert resolver.is_ignored_rel(rel, is_dir=is_dir) == resolver.is_ignored(
                root / rel, is_dir=is_dir), rel

    def test_nested_repo_tracked_exemption_matches_path_api(self, tmp_path):
        root = tmp_path / 'repo'
        root.mkdir()
        (root / '.git').write_text('gitdir: x\n', encoding='utf-8')
        (root / '.gitignore').write_text('*.log\nsub_dir/\n', encoding='utf-8')
        (root / 'sub').mkdir()
        (root / 'sub' / '.git').write_text('gitdir: x\n', encoding='utf-8')
        (root / 'sub' / 'deep').mkdir()
        resolver = IgnoreResolver(root)
        # Seed the per-repo tracked caches instead of spawning git, mirroring the real
        # tracked sets (files + ancestor dirs) for the root repo and the nested repo.
        resolver._tracked_cache[root.resolve()] = (
            {'tracked.log', 'sub_dir/tracked2.log'}, {'sub_dir'})
        resolver._tracked_cache[(root / 'sub').resolve()] = (
            {'nested.log', 'deep/n.log'}, {'deep'})

        cases = [
            ('tracked.log', False), ('missing.log', False), ('sub_dir', True),
            ('sub_dir/tracked2.log', False), ('nonexistent_dir', True),
            ('sub/nested.log', False), ('sub/missing.log', False),
            ('sub/deep', True), ('sub/deep/n.log', False), ('sub', True),
        ]
        for rel, is_dir in cases:
            assert resolver.is_ignored_rel(rel, is_dir=is_dir) == resolver.is_ignored(
                root / rel, is_dir=is_dir), rel
            assert resolver.is_git_tracked_rel(rel, is_dir=is_dir) == resolver.is_git_tracked(
                root / rel, is_dir=is_dir), rel


class TestCompiledGlobParity:
    @pytest.mark.parametrize('pattern', [
        '*.py', '*.PY', '**/*.py', '**/*.md', 'agent_cascade/*.py',
        'src/**/*.ts', '?a.txt', '[ab].txt', 'a[!b].txt', '*.py,*.json',
    ])
    def test_compiled_include_matches_reference(self, pattern):
        matcher = grep_mod._compile_rg_glob(pattern)
        for rel in ['a.py', 'sub/a.py', 'agent_cascade/grep.py',
                    'agent_cascade/operation_manager/grep.py', 'top.md', 'sub/top.md',
                    'A.PY', 'src/x/y/z.ts', 'ba.txt', 'aa.txt', 'b.json']:
            base = rel.rsplit('/', 1)[-1]
            assert matcher(rel, base) == grep_mod._rg_glob_match(rel, pattern), (pattern, rel)

    @pytest.mark.parametrize('pattern', ['*.log', 'route*', '*.TXT', '?.md', '[ab].py'])
    def test_compiled_exclude_matches_reference(self, pattern):
        matcher = grep_mod._compile_basename_glob(pattern)
        for name in ['a.log', 'route.py', 'route', 'ROUTE.py', 'A.TXT',
                     'x.md', 'xy.md', 'a.py', 'b.py', 'c.py']:
            assert matcher(name) == grep_mod._exclude_matches(name, pattern), (pattern, name)

    def test_default_excludes_and_ignored_parts_match_fnmatch(self):
        names = ['a.py', 'a.exe', 'a.zip', 'a.gz', 'a.tar', 'a.pdb', 'a.so',
                 'a.dll', 'a.ZIP', 'a.exe.txt', '.py']
        for name in names:
            ref = any(fnmatch.fnmatch(name, pat) for pat in grep_mod._DEFAULT_EXCLUDES)
            got = grep_mod._DEFAULT_EXCLUDE_RE.fullmatch(os.path.normcase(name)) is not None
            assert got == ref, name
        parts = list(DEFAULT_IGNORED_DIRS) + ['src', 'NODE_MODULES', 'x.pyc', 'foo']
        for part in parts:
            ref = any(fnmatch.fnmatch(part, pat) for pat in DEFAULT_IGNORED_DIRS)
            assert _is_default_ignored_part(part) == ref, part
