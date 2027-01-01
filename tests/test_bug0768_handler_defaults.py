"""BUG_0768 §3: config handlers fall back to the dataclass/constant default
when the key is absent from ui_cfg (instead of stale inline literals).

Black-box: drive CONFIG_HANDLERS with {} and observe the pool mutation.
Each pool starts from a sentinel value distinct from the expected fallback,
so a no-op handler would fail.
"""
from types import SimpleNamespace

import pytest

from agent_cascade.config_handlers import CONFIG_HANDLERS


def _settings_pool(**sentinels):
    return SimpleNamespace(settings=SimpleNamespace(**sentinels))


@pytest.mark.parametrize('key,expected', [
    ('auto_skill_enabled', False),
    ('loop_max_chars', 60960),
    ('max_turns', 250),
    ('max_auto_rollbacks', 5),
    ('stream_max_silence_seconds', 180.0),
    ('cli_agent_rate_limit_seconds', 5),
    ('cli_agent_agy_auth_volume', 'cli_agent_agy_auth'),
])
def test_handler_falls_back_to_default_when_key_absent(key, expected):
    sentinel = 'sentinel' if isinstance(expected, str) else type(expected)('999999') if isinstance(expected, float) else 999999
    pool = _settings_pool(**{key: sentinel})
    CONFIG_HANDLERS[key]({}, pool, [])
    assert getattr(pool.settings, key) == expected


def test_tool_result_max_chars_falls_back_to_default_when_key_absent():
    pool = SimpleNamespace(llm_cfg={'tool_result_max_chars': 999999})
    CONFIG_HANDLERS['tool_result_max_chars']({}, pool, [])
    assert pool.llm_cfg['tool_result_max_chars'] == 25000


@pytest.mark.parametrize('key,expected', [
    ('grep_char_limit', 12000),
    ('shell_char_limit', 8000),
    ('code_char_limit', 8000),
    ('list_dir_char_limit', 8000),
    ('read_file_max_chars', 4000),
])
def test_char_limit_factory_falls_back_to_default_when_key_absent(key, expected):
    pool = SimpleNamespace(llm_cfg={key: 999999})
    CONFIG_HANDLERS[key]({}, pool, [])
    assert pool.llm_cfg[key] == expected
