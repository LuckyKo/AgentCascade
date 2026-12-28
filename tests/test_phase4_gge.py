"""Phase 4 (GGE) AC tweaks: C1 env seams, gge_scene registration, scoped
call_cli_agent mounts, story-firewall hook in register_skill_from_content."""
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import yaml

from agent_cascade import settings
from agent_cascade.engine import cli_agent_runner as runner
from agent_cascade.skills.manager import SkillManager

CANON = {'places': ['The Sunken Crypt'], 'characters': [{'name': 'Kaelen Vane'}]}


def _skill(name='fw-skill', body='## Instructions\n\nFollow these steps carefully to complete the task. This body has enough characters to pass validation.\n\n1. Step one\n2. Step two\n3. Step three\n'):
    fm = {'name': name, 'description': 'A skill for testing purposes with enough characters',
          'source': 'auto-generated', 'triggers': ['test'], 'generated_by': 'coder',
          'generated_from_task': 'Write a test skill'}
    return f"---\n{yaml.dump(fm)}---\n\n{body}"


def _manager(tmp_path, monkeypatch):
    m = SkillManager()
    m._metrics_file = tmp_path / 'metrics.json'
    base = tmp_path / 'agents' / 'global'
    m._pending_dir = base / 'pending-skills'
    m._candidates_dir = base / 'candidates'
    m._production_skills_dir = base / 'skills'
    return m


# ── C1 ───────────────────────────────────────────────────────────────────────

def test_resolve_agents_dir_default_and_env(monkeypatch, tmp_path):
    monkeypatch.delenv('AGENT_CASCADE_AGENTS_DIR', raising=False)
    assert settings.resolve_agents_dir(fallback=tmp_path) == tmp_path / 'agents'
    monkeypatch.setenv('AGENT_CASCADE_AGENTS_DIR', str(tmp_path / 'souls'))
    assert settings.resolve_agents_dir(fallback=tmp_path) == tmp_path / 'souls'


def test_shared_skills_dir_unset_and_set(monkeypatch, tmp_path):
    monkeypatch.delenv('AGENT_CASCADE_SHARED_SKILLS_DIR', raising=False)
    assert settings.resolve_shared_skills_dir() is None
    monkeypatch.setenv('AGENT_CASCADE_SHARED_SKILLS_DIR', str(tmp_path / 'shared'))
    assert settings.resolve_shared_skills_dir() == tmp_path / 'shared'


def test_skill_manager_shared_dir_roots(monkeypatch, tmp_path):
    monkeypatch.setenv('AGENT_CASCADE_SHARED_SKILLS_DIR', str(tmp_path / 'shared'))
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'm.json'))
    m = SkillManager()
    assert m._production_skills_dir == tmp_path / 'shared' / 'skills'
    assert m._candidates_dir == tmp_path / 'shared' / 'candidates'
    assert m._pending_dir == tmp_path / 'shared' / 'pending-skills'


def test_skill_manager_unset_keeps_defaults(monkeypatch, tmp_path):
    monkeypatch.delenv('AGENT_CASCADE_SHARED_SKILLS_DIR', raising=False)
    monkeypatch.setenv('AGENT_CASCADE_SKILLS_METRICS_FILE', str(tmp_path / 'm.json'))
    m = SkillManager()
    assert not hasattr(m, '_production_skills_dir')


# ── (5) story firewall ───────────────────────────────────────────────────────

def test_firewall_rejects_canon_term_no_disk_write(tmp_path, monkeypatch):
    canon_file = tmp_path / 'canon.json'
    canon_file.write_text(json.dumps(CANON), encoding='utf-8')
    monkeypatch.setenv('AGENT_CASCADE_SKILL_CANON_FILE', str(canon_file))
    m = _manager(tmp_path, monkeypatch)
    ok, errors = m.register_skill_from_content(_skill(body='## Instructions\n\nVisit The Sunken Crypt now.\n'))
    assert ok is False and any('Sunken Crypt' in e for e in errors)
    assert not m._pending_dir.exists()  # hook runs before any write


def test_firewall_clean_passes_with_canon(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILL_CANON_JSON', json.dumps(CANON))
    m = _manager(tmp_path, monkeypatch)
    ok, _ = m.register_skill_from_content(_skill())
    assert ok is True


def test_firewall_fail_open_only_when_unconfigured(tmp_path, monkeypatch):
    monkeypatch.delenv('AGENT_CASCADE_SKILL_CANON_FILE', raising=False)
    monkeypatch.delenv('AGENT_CASCADE_SKILL_CANON_JSON', raising=False)
    m = _manager(tmp_path, monkeypatch)
    ok, _ = m.register_skill_from_content(_skill(body='## Instructions\n\nFollow these steps carefully to complete the task. This body has enough characters to pass validation. The Sunken Crypt appears.\n\n1. Step one\n'))
    assert ok is True  # no canon source configured


def test_firewall_checker_raising_fails_closed(tmp_path, monkeypatch):
    def _boom(_text):
        raise RuntimeError('canon backend down')
    m = _manager(tmp_path, monkeypatch)
    m._skill_canon_checker = _boom
    ok, errors = m.register_skill_from_content(_skill())
    assert ok is False and errors and not m._pending_dir.exists()


def test_firewall_bad_canon_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_SKILL_CANON_FILE', str(tmp_path / 'missing.json'))
    m = _manager(tmp_path, monkeypatch)
    ok, errors = m.register_skill_from_content(_skill())
    assert ok is False and errors


# ── (3) gge_scene ────────────────────────────────────────────────────────────

def _fake_agent():
    class A:
        function_map = {}
        system_message = ''
    return A()


_GGE_SCENE_PATH = Path(__file__).resolve().parent.parent.parent / 'gge_ac' / 'tools' / 'gge_scene.py'


@pytest.mark.skipif(not _GGE_SCENE_PATH.is_file(), reason='GGE tree (gge_ac/tools/gge_scene.py) not present — standalone AC checkout')
def test_gge_scene_registered_when_bridge_configured(monkeypatch):
    from agent_cascade.agent_factory import register_standard_tools
    scene = _GGE_SCENE_PATH
    monkeypatch.setenv('GGE_BRIDGE_URL', 'http://127.0.0.1:8765')
    monkeypatch.setenv('GGE_SCENE_TOOL_PATH', str(scene))
    agent = _fake_agent()
    register_standard_tools(agent, NS(), 'gamemaster')
    assert 'gge_scene' in agent.function_map
    assert agent.function_map['gge_scene'].name == 'gge_scene'


def test_gge_scene_absent_without_bridge(monkeypatch):
    from agent_cascade.agent_factory import register_standard_tools
    monkeypatch.delenv('GGE_BRIDGE_URL', raising=False)
    agent = _fake_agent()
    register_standard_tools(agent, NS(), 'gamemaster')
    assert 'gge_scene' not in agent.function_map


# ── (4) scoped call_cli_agent ────────────────────────────────────────────────

def _prepare(monkeypatch, tmp_path, *, workspace, ro, extra_paths=None):
    from agent_cascade.engine.cli_agent_adapters import get_adapter
    monkeypatch.setattr(runner, '_LOGS_DIR', tmp_path)
    monkeypatch.setattr(runner, '_cli_agent_image', lambda h, p: 'cli_agent:all')
    monkeypatch.setattr(runner, '_binary_in_image', lambda image, binary: True)
    pool = NS(settings=NS(cli_agent_enabled={'claude_code': True}, cli_agent_images={},
                          cli_agent_models={}, cli_agent_paths_ro=False,
                          max_cli_agent_children=2, cli_agent_agy_auth_volume=''),
              operation_manager=NS(extra_work_folders_ro=ro))
    return runner.prepare_cli_agent_run(
        adapter=get_adapter('claude_code'), task='t', workspace=str(workspace),
        permission_posture='acceptEdits', pool=pool, caller_name='c',
        extra_paths=[str(p) for p in (extra_paths or [])])


def test_scoped_ro_mounts_and_excludes_parent(tmp_path, monkeypatch):
    runs = tmp_path / 'runs'
    run_dir = runs / 'run1'
    (run_dir / 'game').mkdir(parents=True)
    templates = tmp_path / 'templates'; templates.mkdir()
    skills = tmp_path / 'skills'; skills.mkdir()
    monkeypatch.setenv('AGENT_CASCADE_CLI_AGENT_SCOPED_ROOT', str(run_dir))
    prepared = _prepare(monkeypatch, tmp_path, workspace=run_dir / 'game',
                        ro=[str(templates), str(skills), str(runs), str(tmp_path)])
    assert prepared.early_result is None
    joined = ' '.join(prepared.docker_cmd).replace('\\', '/')
    assert 'templates:/extra_ro_' in joined and 'skills:/extra_ro_' in joined
    assert ':ro' in joined
    # parent runs/ and AC-root tmp_path must never be mounted
    assert '/runs:/extra_ro_' not in joined and f"{str(tmp_path).replace(chr(92), '/')}:/extra_ro_" not in joined


def test_scoped_rw_outside_root_rejected(tmp_path, monkeypatch):
    run_dir = tmp_path / 'runs' / 'run1'; (run_dir / 'game').mkdir(parents=True)
    monkeypatch.setenv('AGENT_CASCADE_CLI_AGENT_SCOPED_ROOT', str(run_dir))
    with pytest.raises(ValueError):
        _prepare(monkeypatch, tmp_path, workspace=tmp_path, ro=[])


def test_unscoped_behavior_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv('AGENT_CASCADE_CLI_AGENT_SCOPED_ROOT', raising=False)
    prepared = _prepare(monkeypatch, tmp_path, workspace=tmp_path, ro=[str(tmp_path)])
    assert prepared.early_result is None
    assert not any(':ro' in str(x) for x in prepared.docker_cmd)  # cli_agent_paths_ro False
