"""GGE fix (b): root mint env seams in create_app.

AGENT_CASCADE_ROOT_NAME / AGENT_CASCADE_ROOT_AGENT_CLASS let a managed boot
mint the root as e.g. GameMaster instead of always orchestrator/'Maine'.
Unset env must be byte-identical to the pre-existing behaviour.
"""

import pytest

from agent_cascade.api_server import _resolve_root_session_name, _root_mint_kwargs


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv('AGENT_CASCADE_ROOT_NAME', raising=False)
    monkeypatch.delenv('AGENT_CASCADE_ROOT_AGENT_CLASS', raising=False)


def test_root_name_unset_config_wins_over_persisted():
    assert _resolve_root_session_name(
        {'session_name': 'CfgName'}, load_fn=lambda: 'Persisted') == 'CfgName'


def test_root_name_unset_no_config_uses_persisted():
    assert _resolve_root_session_name({}, load_fn=lambda: 'Persisted') == 'Persisted'
    assert _resolve_root_session_name(None, load_fn=lambda: 'Persisted') == 'Persisted'


def test_root_name_env_beats_config(monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_ROOT_NAME', 'GameMaster')
    assert _resolve_root_session_name(
        {'session_name': 'Maine'}, load_fn=lambda: 'Persisted') == 'GameMaster'


def test_mint_kwargs_unset_unchanged_no_agent_class():
    kwargs = _root_mint_kwargs('orchestrator soul text')
    assert kwargs == {'system_message_content': 'orchestrator soul text'}
    assert 'agent_class' not in kwargs  # funnel default 'orchestrator' applies


def test_mint_kwargs_env_set_passes_class_and_blanks_only_argument(monkeypatch):
    monkeypatch.setenv('AGENT_CASCADE_ROOT_AGENT_CLASS', 'gamemaster')
    sys_content = 'orchestrator soul text'
    assert sys_content  # caller's guard variable stays non-empty
    assert _root_mint_kwargs(sys_content) == {
        'system_message_content': '', 'agent_class': 'gamemaster'}


def test_mint_kwargs_empty_env_is_unset():
    assert _root_mint_kwargs('sys', env='') == {'system_message_content': 'sys'}
