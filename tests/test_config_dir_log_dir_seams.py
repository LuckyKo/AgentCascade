"""Seam tests for the unified config-dir (C2) and console-log-dir (C3) env knobs.

Every case pairs an ON arm (the env var relocates the path) with an OFF control
arm (unset → the historical default is unchanged), so a test that only ever saw
the ON value could not pass vacuously. See skill
three-layer-proof-for-a-new-behavior-flag.

C2: ``AGENT_CASCADE_CONFIG_DIR`` is honored by the single shared resolver
``agent_cascade.settings.resolve_config_dir``; every site routes through it.
C3: ``AGENT_CASCADE_LOG_DIR`` relocates the console_<id>.log directory.
"""
import inspect
import json
import logging
import os
from pathlib import Path

import pytest

from agent_cascade import settings


# ---- resolver unit (the single helper every C2 site calls) -----------------

def test_resolve_config_dir_env_set():
    """C2 ON: AGENT_CASCADE_CONFIG_DIR relocates the resolved config dir verbatim."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(Path('D:/tmp/gge_run/config')))
        assert settings.resolve_config_dir() == Path('D:/tmp/gge_run/config')


def test_resolve_config_dir_unset_falls_back_to_project_config():
    """C2 OFF control arm: unset → the project's own config/ dir (unchanged default)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        expected = Path(settings.__file__).resolve().parent.parent / 'config'
        assert settings.resolve_config_dir() == expected


def test_resolve_config_dir_fallback_used_when_env_unset():
    """A caller-supplied fallback is used only when the env var is unset; the env
    var still wins when set (shared_init passes project_root as this fallback)."""
    proj_root = Path('D:/tmp/gge_proj')
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        assert settings.resolve_config_dir(fallback=proj_root) == proj_root / 'config'
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(Path('D:/tmp/gge_run/config')))
        assert settings.resolve_config_dir(fallback=proj_root) == Path('D:/tmp/gge_run/config')


# ---- media_gen (2 sites) ---------------------------------------------------

def test_media_gen_path_honors_env(tmp_path):
    """C2: media_gen settings live in the resolved config dir's pool_settings file."""
    from agent_cascade.instance_id import instance_scoped_filename
    from agent_cascade.media_gen_config import media_gen_config_path as _media_gen_config_path
    cfg = tmp_path / 'cfg'
    pool_name = instance_scoped_filename('pool_settings')
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_TEST_CONFIG_DIR', raising=False)
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(cfg))
        assert _media_gen_config_path() == cfg / pool_name
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        default = Path(settings.__file__).resolve().parent.parent / 'config' / pool_name
        assert _media_gen_config_path() == default


def test_media_gen_path_test_config_dir_wins(tmp_path):
    """The test-only config-dir redirect wins over AGENT_CASCADE_CONFIG_DIR."""
    from agent_cascade import media_gen_config
    from agent_cascade.instance_id import instance_scoped_filename
    test_dir = tmp_path / 'isolated'
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_TEST_CONFIG_DIR', str(test_dir))
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(tmp_path / 'prod'))
        assert media_gen_config.pool_settings_path() == test_dir / instance_scoped_filename('pool_settings')


def _closure_paths(fn, seen=None):
    """Collect every Path reachable through fn.__closure__ (transitively)."""
    seen = seen if seen is not None else set()
    out = []
    if id(fn) in seen:
        return out
    seen.add(id(fn))
    cells = getattr(fn, '__closure__', None) or ()
    for cell in cells:
        try:
            val = cell.cell_contents
        except ValueError:
            continue
        if isinstance(val, Path):
            out.append(val)
        elif callable(val):
            out.extend(_closure_paths(val, seen))
    return out


def _paths_under_routes(router, wanted_path):
    """Return the closure Paths reachable from the route whose path matches."""
    found = []
    for route in getattr(router, 'routes', []):
        endpoint = getattr(route, 'endpoint', None)
        if getattr(route, 'path', None) == wanted_path and callable(endpoint):
            found.extend(_closure_paths(endpoint))
    return found


def test_api_server_media_gen_route_honors_env(tmp_path):
    """C2: api_server's media_gen router reads the shared store via the resolver."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent_cascade import media_gen_config
    from agent_cascade.api_server import build_media_gen_router
    from agent_cascade.instance_id import instance_scoped_filename
    from agent_cascade.tools.media_gen import _invalidate_media_gen_config
    cfg = tmp_path / 'cfg'
    pool_name = instance_scoped_filename('pool_settings')
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_TEST_CONFIG_DIR', raising=False)
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(cfg))
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / pool_name).write_text(json.dumps({'media_gen': {'timeout': 321}}), encoding='utf-8')
        _invalidate_media_gen_config()
        try:
            app = FastAPI()
            app.include_router(build_media_gen_router())
            with TestClient(app) as client:
                resp = client.get('/api/media_gen')
            assert resp.status_code == 200
            assert resp.json()['timeout'] == 321
        finally:
            _invalidate_media_gen_config()
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        default = Path(settings.__file__).resolve().parent.parent / 'config' / pool_name
        assert media_gen_config.pool_settings_path() == default


# ---- MCP (4 sites) ---------------------------------------------------------

def test_helpers_mcp_path_honors_env(tmp_path):
    """C2: engine.helpers._mcp_servers_path honors the config-dir override."""
    from agent_cascade.engine.helpers import _mcp_servers_path
    cfg = tmp_path / 'cfg'
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(cfg))
        assert _mcp_servers_path() == cfg / 'mcp_servers.json'
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        default = Path(settings.__file__).resolve().parent.parent / 'config' / 'mcp_servers.json'
        assert _mcp_servers_path() == default


def test_system_info_mcp_path_honors_env(tmp_path):
    """C2: tools.custom.system_info._mcp_servers_path honors the config-dir override."""
    from agent_cascade.tools.custom import system_info
    cfg = tmp_path / 'cfg'
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(cfg))
        assert system_info._mcp_servers_path() == cfg / 'mcp_servers.json'
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        default = Path(settings.__file__).resolve().parent.parent / 'config' / 'mcp_servers.json'
        assert system_info._mcp_servers_path() == default


def test_api_server_mcp_router_honors_env(tmp_path):
    """C2: api_server's MCP router resolves its config path via the resolver."""
    from unittest.mock import MagicMock
    from agent_cascade.api_server import build_mcp_router
    cfg = tmp_path / 'cfg'
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(cfg))
        router = build_mcp_router(MagicMock())
        assert cfg / 'mcp_servers.json' in _paths_under_routes(router, '/api/mcp-config')
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        router = build_mcp_router(MagicMock())
        default = Path(settings.__file__).resolve().parent.parent / 'config' / 'mcp_servers.json'
        assert default in _paths_under_routes(router, '/api/mcp-config')


def _first_probed_path(fn):
    """Run fn while recording every Path.exists() argument; return the first one.

    ``initialize_mcp_servers``'s first filesystem call is ``mcp_config_path.exists()``,
    so this captures the resolved MCP path without depending on the app's custom logger
    sinks or on closure internals. Returning False short-circuits before the pool is touched.
    """
    from unittest.mock import patch
    probed = []
    def fake_exists(self, *a, **k):
        probed.append(Path(self))
        return False
    with patch.object(Path, 'exists', fake_exists):
        fn()
    return probed[0] if probed else None


def test_shared_init_mcp_path_honors_env(tmp_path):
    """C2: shared_init resolves the MCP path to the env config dir, NOT the caller's
    project_root, when AGENT_CASCADE_CONFIG_DIR is set (tests pass arbitrary tmp roots)."""
    from unittest.mock import MagicMock
    from agent_cascade.shared_init import initialize_mcp_servers
    env_dir = tmp_path / 'envcfg'
    project_root = tmp_path / 'projroot'
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_CONFIG_DIR', str(env_dir))
        got = _first_probed_path(
            lambda: initialize_mcp_servers(MagicMock(), project_root))
    assert got == env_dir / 'mcp_servers.json'


def test_shared_init_mcp_path_falls_back_to_project_root(tmp_path):
    """C2 OFF control arm: env unset → shared_init still reads project_root/config
    (preserving the existing tmp-root behavior its own tests rely on)."""
    from unittest.mock import MagicMock
    from agent_cascade.shared_init import initialize_mcp_servers
    project_root = tmp_path / 'projroot'
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_CONFIG_DIR', raising=False)
        got = _first_probed_path(
            lambda: initialize_mcp_servers(MagicMock(), project_root))
    assert got == project_root / 'config' / 'mcp_servers.json'


# ---- log dir (C3) ----------------------------------------------------------

def _filehandler_path(logger_name):
    logger = logging.getLogger(logger_name)
    for h in logger.handlers:
        base = getattr(h, 'baseFilename', None)
        if base:
            return Path(base)
    return None


def _clear_console_handlers(logger_name):
    logger = logging.getLogger(logger_name)
    for h in list(logger.handlers):
        if getattr(h, 'baseFilename', None):
            logger.removeHandler(h)


def test_log_dir_honors_env(tmp_path):
    """C3 ON: AGENT_CASCADE_LOG_DIR relocates console_<id>.log."""
    from agent_cascade import log
    from unittest.mock import patch
    iid = 'c3logon'
    logd = tmp_path / 'consolelogs'
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv('AGENT_CASCADE_LOG_DIR', str(logd))
        mp.setenv('AGENT_CASCADE_INSTANCE_ID', iid)
        logger_name = f'agent_cascade_logger.{iid}'
        _clear_console_handlers(logger_name)
        log.setup_logger()
        p = _filehandler_path(logger_name)
        assert p is not None and p.parent == logd and p.name == f'console_{iid}.log'
        _clear_console_handlers(logger_name)


def test_log_dir_ignores_workspace_var(tmp_path):
    """C3 production-realistic control arm: the framework sets AGENT_CASCADE_DEFAULT_WORKSPACE
    unconditionally at import time, so it is present in every deployment. It must NOT relocate
    the console log — only an explicit AGENT_CASCADE_LOG_DIR does (this is what keeps the
    "unset = unchanged" contract intact for existing deployments)."""
    from agent_cascade import log
    iid = 'c3logws'
    ws = tmp_path / 'workspace'
    expected_parent = Path(log.__file__).resolve().parent.parent / 'logs'
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_LOG_DIR', raising=False)
        mp.setenv('AGENT_CASCADE_DEFAULT_WORKSPACE', str(ws))
        mp.setenv('AGENT_CASCADE_INSTANCE_ID', iid)
        logger_name = f'agent_cascade_logger.{iid}'
        _clear_console_handlers(logger_name)
        log.setup_logger()
        p = _filehandler_path(logger_name)
        assert p is not None and p.parent == expected_parent and p.name == f'console_{iid}.log'
        _clear_console_handlers(logger_name)


def test_log_dir_unset_falls_back_to_project_logs(tmp_path):
    """C3 OFF control arm: neither var set → the historical <project root>/logs."""
    from agent_cascade import log
    iid = 'c3logdef'
    expected_parent = Path(log.__file__).resolve().parent.parent / 'logs'
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv('AGENT_CASCADE_LOG_DIR', raising=False)
        mp.delenv('AGENT_CASCADE_DEFAULT_WORKSPACE', raising=False)
        mp.setenv('AGENT_CASCADE_INSTANCE_ID', iid)
        logger_name = f'agent_cascade_logger.{iid}'
        _clear_console_handlers(logger_name)
        log.setup_logger()
        p = _filehandler_path(logger_name)
        assert p is not None and p.parent == expected_parent and p.name == f'console_{iid}.log'
        _clear_console_handlers(logger_name)
