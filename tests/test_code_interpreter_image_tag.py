"""
Test that the code interpreter Docker image tag is content-derived from the
Dockerfile + requirements file, so editing either file forces a rebuild for
newly spawned containers.

The pure _compute_docker_image_tag helper tests do NOT require Docker (temp files
are used for hash input, subprocess.run is mocked). The tests that construct
CodeInterpreter DO require a Docker daemon — CodeInterpreter.__init__ calls
_check_docker_availability() unconditionally — so they are marked requires_docker
and skip cleanly on a runner without Docker.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

TAG_RE = re.compile(r'^code-interpreter:[0-9a-f]{12}$')


class TestComputeDockerImageTag(unittest.TestCase):
    """Tests for the _compute_docker_image_tag helper."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.dockerfile = os.path.join(self.tmpdir, 'code_interpreter_image.dockerfile')
        self.requirements = os.path.join(self.tmpdir, 'code_interpreter_requirements.txt')
        with open(self.dockerfile, 'w') as f:
            f.write('FROM python:3.12.12-slim\nRUN pip install -r code_interpreter_requirements.txt\n')
        with open(self.requirements, 'w') as f:
            f.write('aiohttp\nbeautifulsoup4\nnumpy\n')

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_tag_format_when_both_files_exist(self):
        """Helper returns code-interpreter:<12-hex> when both inputs exist."""
        from agent_cascade.tools.code_interpreter import _compute_docker_image_tag
        tag = _compute_docker_image_tag(self.dockerfile, self.requirements)
        self.assertRegex(tag, TAG_RE)

    def test_requirements_change_changes_tag(self):
        """Editing the requirements file yields a different tag (core guarantee)."""
        from agent_cascade.tools.code_interpreter import _compute_docker_image_tag
        tag_before = _compute_docker_image_tag(self.dockerfile, self.requirements)
        with open(self.requirements, 'w') as f:
            f.write('aiohttp\nbeautifulsoup4\nnumpy\npandas\n')  # added a line
        tag_after = _compute_docker_image_tag(self.dockerfile, self.requirements)
        self.assertNotEqual(tag_before, tag_after)
        self.assertRegex(tag_after, TAG_RE)

    def test_dockerfile_change_changes_tag(self):
        """Editing the Dockerfile yields a different tag."""
        from agent_cascade.tools.code_interpreter import _compute_docker_image_tag
        tag_before = _compute_docker_image_tag(self.dockerfile, self.requirements)
        with open(self.dockerfile, 'w') as f:
            f.write('FROM python:3.12.13-slim\nRUN pip install -r code_interpreter_requirements.txt\n')
        tag_after = _compute_docker_image_tag(self.dockerfile, self.requirements)
        self.assertNotEqual(tag_before, tag_after)

    def test_tag_is_stable_for_unchanged_files(self):
        """Same file contents → same tag across calls (no import-time caching needed)."""
        from agent_cascade.tools.code_interpreter import _compute_docker_image_tag
        self.assertEqual(_compute_docker_image_tag(self.dockerfile, self.requirements),
                         _compute_docker_image_tag(self.dockerfile, self.requirements))

    def test_missing_files_fall_back_to_default(self):
        """Missing input file(s) → safe default tag, no exception raised."""
        from agent_cascade.tools.code_interpreter import _compute_docker_image_tag
        missing = os.path.join(self.tmpdir, 'does_not_exist.txt')
        self.assertEqual(_compute_docker_image_tag(missing, self.requirements), 'code-interpreter:latest')
        self.assertEqual(_compute_docker_image_tag(self.dockerfile, missing), 'code-interpreter:latest')
        self.assertEqual(_compute_docker_image_tag(missing, missing), 'code-interpreter:latest')


class TestCodeInterpreterImageName(unittest.TestCase):
    """Tests that CodeInterpreter.docker_image_name is content-derived."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @pytest.mark.requires_docker  # CodeInterpreter.__init__ -> _check_docker_availability()
    def test_docker_image_name_is_content_derived(self):
        """docker_image_name matches the helper output for the real resource dir."""
        from agent_cascade.tools.code_interpreter import (CodeInterpreter, DOCKER_IMAGE_FILE,
                                                          DOCKER_REQUIREMENTS_FILE, _compute_docker_image_tag)
        ci = CodeInterpreter(cfg={'work_dir': self.tmpdir})
        if os.path.exists(DOCKER_IMAGE_FILE) and os.path.exists(DOCKER_REQUIREMENTS_FILE):
            self.assertEqual(ci.docker_image_name, _compute_docker_image_tag())
            self.assertNotEqual(ci.docker_image_name, 'code-interpreter:latest')
            self.assertRegex(ci.docker_image_name, TAG_RE)
        else:
            # Resource files absent (test env without repo resources) — fallback tag is acceptable.
            self.assertTrue(ci.docker_image_name.startswith('code-interpreter:'))


class TestBuildDockerImage(unittest.TestCase):
    """Tests for _build_docker_image short-circuit and rebuild behavior (mocked subprocess)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        from agent_cascade.tools.code_interpreter import CodeInterpreter
        self.ci = CodeInterpreter(cfg={'work_dir': self.tmpdir})

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    @staticmethod
    def _fake_run(stdout='', returncode=0, stderr=''):
        """Build a subprocess.run replacement returning canned results."""
        class Result:
            pass

        r = Result()
        r.stdout = stdout
        r.stderr = stderr
        r.returncode = returncode
        return mock.Mock(return_value=r)

    @pytest.mark.requires_docker  # CodeInterpreter.__init__ -> _check_docker_availability()
    def test_short_circuits_when_image_exists(self):
        """docker images -q returns non-empty → no docker build call."""
        with mock.patch('subprocess.run', side_effect=self._fake_run(stdout='abc123\n')) as m:
            self.ci._build_docker_image()
        for call in m.call_args_list:
            args = call.args[0] if call.args else call.kwargs.get('args', [])
            self.assertNotIn('build', args)

    @pytest.mark.requires_docker  # CodeInterpreter.__init__ -> _check_docker_availability()
    def test_builds_when_image_missing(self):
        """docker images -q returns empty → docker build is called with the hashed tag."""
        with mock.patch('subprocess.run', side_effect=self._fake_run(stdout='')) as m:
            self.ci._build_docker_image()
        build_calls = [c for c in m.call_args_list if 'build' in (c.args[0] if c.args else [])]
        self.assertEqual(len(build_calls), 1)
        cmd = build_calls[0].args[0]
        # Build command must target the content-hashed tag
        idx = cmd.index(self.ci.docker_image_name)
        self.assertEqual(cmd[idx - 1], '-t')


class TestSandboxGitReadOnlyWrapper(unittest.TestCase):
    """BUG_0682: sandbox git must be read-only by construction (wrapper
    allowlist), because code_interpreter has no approval/security guard."""

    @classmethod
    def setUpClass(cls):
        cls.res_dir = os.path.join(os.path.dirname(__file__), '..',
                                   'agent_cascade', 'tools', 'resource')
        with open(os.path.join(cls.res_dir, 'git_readonly_wrapper.sh')) as f:
            cls.wrapper = f.read()
        with open(os.path.join(cls.res_dir, 'code_interpreter_image.dockerfile')) as f:
            cls.dockerfile = f.read()

    def _allowlisted(self):
        # The read-only case arm: lines between `case "$subcommand" in` and `;;`.
        arm = self.wrapper.split('case "$subcommand" in', 1)[1].split(';;', 1)[0]
        return set(tok.rstrip(')') for tok in arm.replace('|', ' ').split())

    def test_allowlist_is_exactly_the_read_only_set(self):
        self.assertEqual(self._allowlisted(), {
            'status', 'diff', 'log', 'show', 'rev-parse', 'ls-files',
            'check-ignore', 'blame', 'cat-file', 'describe', 'grep', 'shortlog'})

    def test_mutating_verbs_not_allowlisted(self):
        for verb in ('commit', 'push', 'reset', 'checkout', 'add', 'stash',
                     'merge', 'rebase', 'branch', 'tag', 'config', 'init',
                     'clone', 'fetch', 'pull', 'am', 'cherry-pick'):
            self.assertNotIn(verb, self._allowlisted())

    def test_wrapper_is_read_only_env(self):
        self.assertIn('env GIT_OPTIONAL_LOCKS=0', self.wrapper)  # exec line, not comment
        self.assertIn('REAL_GIT=/usr/bin/git', self.wrapper)

    def test_dockerfile_installs_wrapper(self):
        self.assertIn('COPY git_readonly_wrapper.sh /usr/local/bin/git',
                      self.dockerfile)
        self.assertIn('chmod +x /usr/local/bin/git', self.dockerfile)

    def test_functional_readonly_via_sh(self):
        """Run the wrapper (REAL_GIT retargeted to host git) against a temp
        repo: status passes, commit is rejected, global-flag -C is honored."""
        git = shutil.which('git')
        if not git:
            self.skipTest('host git not on PATH')
        if not shutil.which('sh'):
            self.skipTest('no POSIX sh on host (wrapper runs in Linux image)')
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = os.path.join(tmp, 'git')
            with open(wrapper, 'w') as f:
                f.write(self.wrapper.replace('REAL_GIT=/usr/bin/git',
                                             'REAL_GIT=' + git))
            repo = os.path.join(tmp, 'repo')
            subprocess.run([git, 'init', '-q', repo], check=True)
            open(os.path.join(repo, 'a.txt'), 'w').write('x\n')
            r = subprocess.run(['sh', wrapper, '-C', repo, 'status', '--porcelain'],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('?? a.txt', r.stdout)
            r = subprocess.run(['sh', wrapper, '-C', repo, 'commit', '-m', 'x'],
                               capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('read-only', r.stderr)
            r = subprocess.run(['sh', wrapper, '--unknown-flag', 'status'],
                               capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)


class TestSandboxDockerfileShipsGit(unittest.TestCase):
    """BUG_0681: git must ship in the sandbox image so diff/status/log can be
    regenerated inside the sandbox against the /extra_rw_N mount."""

    def test_real_dockerfile_installs_git(self):
        dockerfile = os.path.join(
            os.path.dirname(__file__), '..',
            'agent_cascade', 'tools', 'resource',
            'code_interpreter_image.dockerfile')
        with open(dockerfile) as f:
            text = f.read()
        # git must be an apt package in the install block (content-derived tag
        # then forces a rebuild for newly spawned containers). Line-based:
        # a line that is exactly `git` (grep-level pin per the ticket).
        packages = [line.strip().rstrip('\\').strip() for line in text.splitlines()]
        self.assertIn('git', packages)


if __name__ == '__main__':
    unittest.main()
