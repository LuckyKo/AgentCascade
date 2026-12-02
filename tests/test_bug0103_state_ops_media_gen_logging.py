"""BUG_0103 regression: state_ops / media_gen records must reach the app log sink.

Root cause of the bug: both modules used ``logging.getLogger(__name__)``. Their dotted
names ('agent_cascade.state_ops', 'agent_cascade.tools.media_gen') are SIBLINGS of
'agent_cascade_logger' — the only logger the console/file handlers attach to (log.py:setup_logger)
— so they propagate to an unconfigured root and their DEBUG/INFO records fall to
``logging.lastResort`` (fixed at WARNING) and never reach console.log. The fix routes
both modules through the late-bound ``_AppLoggerProxy`` (single source of truth, now
defined once in agent_cascade.log), which resolves the live ``log.logger`` on every
attribute access.

This test is deterministic and does NOT depend on a live LLM or init_logging(): it
attaches a handler to whatever object ``agent_cascade.log.logger`` currently is (exactly
what the proxy delegates to), sets that logger's level so the records are created, and
asserts a record emitted THROUGH each module proxy lands on the handler. Level and
handlers are restored in ``finally`` so a failure cannot leak state into later tests.
"""

import importlib
import logging

import pytest

import agent_cascade.log as log_mod
import agent_cascade.state_ops as state_ops
import agent_cascade.tools.media_gen as media_gen
from agent_cascade.log import _AppLoggerProxy

# Every module-level logger site swept by BUG_0460 — (import path, logger attr). attr is
# `_logger` for the underscore-named modules. Each entry must expose a module-level logger
# that is the late-bound _AppLoggerProxy, with records reaching the live app sink.
#
# Deliberately OMITTED:
#   - server_restart.py: keeps a plain stdlib logger by an explicit documented contract
#     ("no app dependencies" — its records are warnings meant for stderr at re-exec, a
#     different bug sub-class than BUG_0103). See its module docstring + lines 28-30.
#   - job_driver.py / api_router_pkg/*: eager-import / function-local patterns, out of scope
#     (BUG_0460 plan §4 / §1).
SWEEP_TARGETS = [
    ('agent_cascade.ws_handlers', 'logger'),
    ('agent_cascade.snapshot', 'logger'),
    ('agent_cascade.slot_yield_utils', 'logger'),
    ('agent_cascade.user_message_log', 'logger'),
    ('agent_cascade.async_shell_pkg.kill', 'logger'),
    ('agent_cascade.agents.message_sanitize', 'logger'),
    ('agent_cascade.log_index', 'logger'),
    ('agent_cascade.log_index.indexer', 'logger'),
    ('agent_cascade.compression.agent_invoker', 'logger'),
    ('agent_cascade.compression.core', 'logger'),
    ('agent_cascade.compression.helpers', 'logger'),
    ('agent_cascade.pool.message_queue', 'logger'),
    ('agent_cascade.skills.selector', 'logger'),
    ('agent_cascade.utils.disabled_tools', 'logger'),
    ('agent_cascade.utils.code_path_resolver', '_logger'),
    ('agent_cascade.utils.utils', 'logger'),
    ('agent_cascade.tools.image_gen', 'logger'),
    ('agent_cascade.tools.media_backends.base', 'logger'),
    ('agent_cascade.tools.media_backends.comfyui', 'logger'),
    ('agent_cascade.tools.media_backends.kobold_tts', 'logger'),
    ('agent_cascade.tools.custom.compression_tools', 'logger'),
    ('agent_cascade.tools.custom.propose_skill', 'logger'),
    ('agent_cascade.tools.custom.send_message', 'logger'),
    ('agent_cascade.tools.custom.scan_skills', 'logger'),
    ('agent_cascade.tools.custom.forget_last_tool', 'logger'),
    ('agent_cascade.tools.custom.system_info', 'logger'),
    ('agent_cascade.tools.custom.load_skill', 'logger'),
    ('agent_cascade.tools.custom.file_ops', 'logger'),
    ('agent_cascade.tools.custom.shell_cmd', 'logger'),
    ('agent_cascade.tools.custom.read_logs', 'logger'),
    ('agent_cascade.tools.custom.screen_capture', 'logger'),
]


class _ListHandler(logging.Handler):
    """In-memory handler that keeps emitted records for assertion."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_module_loggers_are_the_canonical_proxy():
    """Regression guard: the deviation (logging.getLogger(__name__)) must not return."""
    assert isinstance(state_ops.logger, _AppLoggerProxy), \
        'state_ops.logger must be the late-bound proxy'
    assert isinstance(media_gen.logger, _AppLoggerProxy), \
        'media_gen.logger must be the late-bound proxy'


def test_records_emitted_through_the_module_loggers_reach_the_sink():
    """A DEBUG/INFO record emitted via state_ops.logger / media_gen.logger must reach
    the handler-bearing sink logger — the exact guarantee the bug was missing."""
    # The proxy resolves log.logger on every call; attach to that same live object.
    sink = log_mod.logger
    handler = _ListHandler()
    handler.setLevel(logging.DEBUG)

    prev_level = sink.level
    sink.addHandler(handler)
    sink.setLevel(logging.DEBUG)
    try:
        state_ops.logger.debug('Saved state %s', 'TEST_MARKER_state_ops')
        media_gen.logger.info('[MediaGen] TEST_MARKER_media_gen VRAM release')
    finally:
        sink.setLevel(prev_level)
        sink.removeHandler(handler)

    msgs = [r.getMessage() for r in handler.records]
    assert any('TEST_MARKER_state_ops' in m for m in msgs), \
        f'state_ops record must reach the sink, got {msgs!r}'
    assert any('[MediaGen] TEST_MARKER_media_gen' in m for m in msgs), \
        f'media_gen record must reach the sink, got {msgs!r}'


@pytest.mark.parametrize('mod_path,attr', SWEEP_TARGETS)
def test_swept_module_loggers_are_the_canonical_proxy(mod_path, attr):
    """Every swept module's logger must be the late-bound proxy (BUG_0460)."""
    mod = importlib.import_module(mod_path)
    assert isinstance(getattr(mod, attr), _AppLoggerProxy), \
        f'{mod_path}.{attr} must be the late-bound _AppLoggerProxy'


@pytest.mark.parametrize('mod_path,attr', SWEEP_TARGETS)
def test_swept_records_reach_the_sink(mod_path, attr):
    """A record emitted through each swept proxy must reach the live app sink — the exact
    guarantee BUG_0103/BUG_0460 is missing when a module keeps logging.getLogger(__name__)."""
    mod = importlib.import_module(mod_path)
    sink = log_mod.logger  # the proxy resolves this live delegate on every call
    handler = _ListHandler()
    handler.setLevel(logging.DEBUG)

    prev_level = sink.level
    sink.addHandler(handler)
    sink.setLevel(logging.DEBUG)
    marker = f'TEST_MARKER_{mod_path.rsplit('.', 1)[-1]}'
    try:
        getattr(mod, attr).debug(marker)
    finally:
        sink.setLevel(prev_level)
        sink.removeHandler(handler)

    msgs = [r.getMessage() for r in handler.records]
    assert any(marker in m for m in msgs), \
        f'{mod_path}.{attr} record must reach the sink, got {msgs!r}'
