"""Regression tests for BUG_04xx: the engine orphan handler must not inject a second
FUNCTION result for a tool call that already has a real one.

On halt/restore ``_handle_orphaned_tool_calls`` closes dangling tool calls with a
``"Tool execution skipped..."`` placeholder. When a call (e.g. a ``call_agent`` whose
child already returned) ALREADY has a real FUNCTION result, that placeholder is a
duplicate for the same ``function_id`` -- a hard OpenAI 400. The handler now pairs by id
against the conversation (same guard the boot/restore close ``_inject_killed_tool_result``
uses) and skips already-answered calls.

The harness is a bare ``ToolExecMixin`` host (pattern from test_terminate_tools.py): the
collaborators the orphan handler touches are stubbed, while the handler, the module-level
``_function_id_of`` and the new ``_answered_function_ids`` remain production code.
"""

import threading

from agent_cascade.engine.tool_execution import ToolExecMixin, _answered_function_ids
from agent_cascade.llm.schema import ASSISTANT, FUNCTION, Message


class _OrphanHarness(ToolExecMixin):
    """Minimal host for ``_handle_orphaned_tool_calls``. ``_append_and_log`` records the
    appended messages WITHOUT touching ``instance.conversation``, so the answered-id scan
    reads exactly the pre-seeded conversation the test controls."""

    def __init__(self):
        self.appended = []

    def _telemetry(self):
        return None

    def _detect_tool(self, out):
        fc = out.get('function_call')
        if not fc:
            return (False, None, None, '')
        return (True, fc['name'], {}, '')

    def _resolve_tool_policy(self, instance):
        return (None, set(), {})

    def _auto_deny_reason(self, template, disabled_tools, function_map, tool_name):
        return None

    def _append_and_log(self, instance, message, **kwargs):
        self.appended.append(message)


class _Instance:
    def __init__(self, conversation):
        self.conversation = conversation
        self._compression_lock = threading.RLock()


def _assistant_call(tool_name, function_id):
    return {'role': 'assistant', 'content': '',
            'function_call': {'name': tool_name, 'arguments': '{}'},
            'extra': {'function_id': function_id}}


def _answered_result(tool_name, function_id, content='REAL CHILD ANSWER'):
    """Production-shape real FUNCTION result already in the conversation."""
    return Message(role=FUNCTION, name=tool_name, content=content,
                   extra={'function_id': function_id, 'tool_success': True})


class TestOrphanPlaceholderGuard:

    def test_skips_placeholder_for_already_answered_call(self):
        """A call whose function_id already has a real result gets NO placeholder."""
        call_id = 'ca_realid'
        instance = _Instance([
            _answered_result('call_agent', call_id),
        ])
        h = _OrphanHarness()
        turn_output = [_assistant_call('call_agent', call_id)]
        response, executed = [], []

        h._handle_orphaned_tool_calls(instance, 'coder', turn_output, executed, response)

        assert h.appended == []
        assert response == []
        assert executed == []

    def test_still_injects_placeholder_for_unanswered_call(self):
        """Control: a genuinely unanswered NON-call_agent tool still receives exactly one
        placeholder (the guard must not suppress the legitimate close)."""
        instance = _Instance([_answered_result('shell_cmd', 'shell_other')])
        h = _OrphanHarness()
        turn_output = [_assistant_call('shell_cmd', 'shell_open')]
        response, executed = [], []

        h._handle_orphaned_tool_calls(instance, 'coder', turn_output, executed, response)

        assert len(h.appended) == 1
        msg = h.appended[0]
        assert msg.role == FUNCTION
        assert msg.extra['function_id'] == 'shell_open'
        assert 'Tool execution skipped' in msg.content
        assert response == [msg]
        assert executed == ['shell_cmd']

    def test_never_closes_call_agent_with_placeholder(self):
        """A call_agent is a tracked delegation: it either already has a real result or
        will get one when the child completes, so it is NEVER closed with a placeholder --
        not even when open. Closing it would be a duplicate FUNCTION result -> 400."""
        instance = _Instance([_answered_result('shell_cmd', 'shell_other')])
        h = _OrphanHarness()
        turn_output = [_assistant_call('call_agent', 'ca_open')]
        response, executed = [], []

        h._handle_orphaned_tool_calls(instance, 'coder', turn_output, executed, response)

        assert h.appended == []
        assert response == []
        assert executed == []

    def test_mixed_open_and_answered_calls(self):
        """One already-answered and one open call in the same turn: only the open one is
        closed."""
        instance = _Instance([
            _answered_result('call_agent', 'ca_realid'),
            _answered_result('grep', 'grep_done'),
        ])
        h = _OrphanHarness()
        turn_output = [
            _assistant_call('call_agent', 'ca_realid'),   # answered -> skip
            _assistant_call('grep', 'grep_done'),         # answered -> skip
            _assistant_call('shell_cmd', 'shell_open'),   # open -> close
        ]
        response, executed = [], []

        h._handle_orphaned_tool_calls(instance, 'coder', turn_output, executed, response)

        ids = {m.extra['function_id'] for m in h.appended}
        assert ids == {'shell_open'}


class TestAnsweredFunctionIdsHelper:
    """Unit coverage for the pairing helper across both message shapes."""

    def test_collects_function_role_ids_from_message_and_dict(self):
        conv = [
            Message(role=ASSISTANT, content='', function_call={'name': 'x', 'arguments': '{}'},
                    extra={'function_id': 'declared_but_unanswered'}),
            Message(role=FUNCTION, name='x', content='r', extra={'function_id': 'fid_msg'}),
            {'role': 'tool', 'tool_call_id': 'tid_dict'},
            {'role': 'tool', 'id': 'id_dict'},
            Message(role=FUNCTION, name='y', content='r', extra={}),  # id-less -> ignored
            {'role': 'user', 'content': 'noise'},
        ]
        assert _answered_function_ids(_Instance(conv)) == {'fid_msg', 'tid_dict', 'id_dict'}

    def test_handles_missing_conversation(self):
        class _NoConv:
            pass

        assert _answered_function_ids(_NoConv()) == set()
        assert _answered_function_ids(_Instance(None)) == set()
