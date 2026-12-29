import asyncio
from agent_cascade.log import _AppLoggerProxy
import time
from typing import TYPE_CHECKING

from agent_cascade.tools.base import BaseTool, register_tool
from agent_cascade.tools.schema_common import tool_params

logger = _AppLoggerProxy()
from agent_cascade import message_outbox, settings
from agent_cascade.agent_instance import ACTIVE_STATES, AgentState
from agent_cascade.operation_manager.path_security import _get_current_instance_name
from agent_cascade.prompts.dna import TOOL_METADATA
from agent_cascade.steering_provenance import SENDER_KIND_AGENT, enqueue_steering_message
from agent_cascade.user_message_log import log_user_message

if TYPE_CHECKING:
    from agent_cascade.agent_pool import AgentPool


@register_tool('send_message', allow_overwrite=True)
class SendMessage(BaseTool):
    """Sends an async message to another running agent or to the user."""

    name = 'send_message'
    description = TOOL_METADATA['send_message']['description']
    parameters = tool_params(
        properties={
            'destination': {
                'type': 'string',
                'description': TOOL_METADATA['send_message']['parameters']['destination']
            },
            'message': {
                'type': 'string',
                'description': TOOL_METADATA['send_message']['parameters']['message']
            }
        },
        required=['destination', 'message'],
    )

    def __init__(self, agent_pool=None, **kwargs):
        super().__init__(**kwargs)
        self.agent_pool: 'AgentPool' = agent_pool

    def call(self, params: str, **kwargs) -> str:
        if not self.agent_pool:
            return 'Error: No agent pool available.'

        parsed = self._verify_json_format_args(params)
        destination = str(parsed.get('destination', '')).strip()
        message = str(parsed.get('message', '')).strip()

        # Additive: an optional structured payload is serialized into the delivered
        # text (the message queue carries plain strings). When omitted, `message` is
        # untouched and behavior is byte-identical to before.
        payload = parsed.get('payload')
        if payload is not None:
            import json
            message = message + '\n\n[PAYLOAD]: ' + json.dumps(payload, ensure_ascii=False, default=str)

        if not destination:
            return 'ERROR: Destination cannot be empty.'
        if not message:
            return 'ERROR: Message content cannot be empty.'

        # Handle user destination
        if destination == 'user':
            return self._send_to_user(message)

        # Handle agent destination
        return self._send_to_agent(destination, message)

    def _get_sender_name(self) -> str:
        """Get the current agent instance name from thread-local storage."""
        return _get_current_instance_name() or 'unknown'

    def _send_to_user(self, message: str) -> str:
        """Push message to frontend via WebSocket as notification."""
        pool = self.agent_pool
        sender = self._get_sender_name()

        try:
            ws_queue = getattr(pool, '_ws_send_queue', None)
            ws_loop = getattr(pool, '_ws_loop', None)

            if not (ws_queue and ws_loop and not ws_loop.is_closed()):
                logger.warning(
                    f"WebSocket unavailable, message to user not delivered via notification: [{sender}] {message}")
                # Audit trail: log the intent even though delivery failed (delivered=False).
                log_user_message(pool, content=message, channel='ui', source_instance=sender,
                                 kind='agent_message', delivered=False)
                return 'Warning: User notification sent but WebSocket unavailable. Message logged.'

            event = {'type': 'agent_message_to_user', 'sender': sender, 'message': message, 'timestamp': time.time()}

            asyncio.run_coroutine_threadsafe(_put_stream_update(ws_queue, event), ws_loop)

            # Audit trail: the WS frame was queued successfully (delivered=True).
            log_user_message(pool, content=message, channel='ui', source_instance=sender,
                             kind='agent_message', delivered=True)

            # Also deliver to the Telegram bridge (phone) if one is attached. This is
            # best-effort and separate from the guaranteed WS push above: it no-ops
            # silently when the bridge isn't running or the phone hasn't messaged us
            # first (no chat_id yet). hasattr guards against a partial/foreign supervisor
            # object; the try/except keeps a bridge failure from breaking the tool.
            supervisor = getattr(pool, 'telegram_supervisor', None)
            if supervisor is not None and hasattr(supervisor, 'notify_user'):
                try:
                    # Tag the Telegram copy with the source agent so a phone user can tell
                    # which agent wrote it (todo 133). Tagging happens HERE, on a TG-only
                    # string: the WS event and the UI audit log above keep the raw text,
                    # and the browser already renders `sender` itself. Format matches the
                    # agent-to-agent tag in `_send_to_agent`. Idempotent: if the message
                    # already carries this exact tag (agent re-sent its own text, or it
                    # echoed a bridged message), do not double it.
                    prefix = f'[MESSAGE from {sender}]: '
                    tg_text = message if message.startswith(prefix) else prefix + message
                    supervisor.notify_user(tg_text)
                except Exception:
                    logger.warning('Telegram notify_user failed (non-fatal)', exc_info=True)

            return ('Message sent successfully to the user (browser notification). '
                    'Phone delivery is best-effort via the Telegram bridge if it is active.')
        except Exception:
            # Log full traceback, don't expose details to caller
            logger.exception('Failed to send message to user via WebSocket')
            return 'Warning: Message queued but notification may not be delivered immediately.'

    def _send_to_agent(self, destination: str, message: str) -> str:
        """Queue message for target agent."""
        pool = self.agent_pool
        sender = self._get_sender_name()

        # Self-message guard
        if destination == sender:
            return 'ERROR: Cannot send a message to yourself.'

        # Thread-safe access: acquire pool lock while checking instance + state
        with pool._pool_lock:
            target_instance = pool.instances.get(destination)

            if target_instance is not None:
                # Use direct .state field (AgentState enum), not get_state() which doesn't exist
                current_state = target_instance.state
                if current_state not in ACTIVE_STATES:
                    # BUG_0396: an IDLE agent still exists and can hold queued messages;
                    # they are delivered on its next explicit start (user steer / call_agent).
                    # Do NOT start it here. TERMINATED agents are gone — keep rejecting.
                    if current_state == AgentState.IDLE:
                        is_idle_target = True
                    else:
                        state_name = current_state.name
                        return (f"ERROR: Agent '{destination}' is currently {state_name}. "
                                'Messages are only delivered to actively running agents.')
                else:
                    is_idle_target = False

        # The target instance no longer exists (reaped / dismissed). When the
        # durable-outbox flag is ON, persist the message so it is delivered on the
        # destination's next (re)registration instead of being dropped. The flag-OFF
        # (or persist-failed) path below is byte-identical to the legacy lossy
        # behavior. Handled OUTSIDE the pool lock so the outbox write never
        # serializes with pool instance operations.
        if target_instance is None:
            # BUG_0094 resolver guard: only persist durably for a destination the pool
            # RECOGNIZES as a real (reaped / dismissed) agent. A name the pool has never
            # tracked — a made-up name, a pasted log filename, ... — is rejected, not
            # queued: the durable outbox must not loosen the resolver to accept
            # arbitrary strings. Pools that don't track known names (minimal fakes
            # without the method) default to the legacy durable-queue behavior.
            is_known = (pool.is_known_instance_name(destination)
                        if hasattr(pool, 'is_known_instance_name') else True)
            if (settings.DURABLE_MESSAGE_OUTBOX_ENABLED and is_known
                    and message_outbox.record_message(destination, sender, message)):
                logger.info(
                    f"[SEND_MESSAGE] durably queued message to '{destination}': "
                    f"no live instance exists; will deliver on next start (sender={sender})")
                return (f"Message queued durably for '{destination}'. "
                        'It will be delivered on their next start.')
            # Flag OFF, unknown destination, or persistence failed: message is dropped —
            # make the drop observable (the recurring AFK report-channel gap).
            logger.warning(
                f"[SEND_MESSAGE] dropped message to '{destination}': "
                f"no agent instance with that name exists (sender={sender})")
            telem = getattr(pool, 'telemetry', None)
            if telem is not None:
                try:
                    telem.record_message_drop(destination, sender)
                except Exception:
                    pass  # telemetry must never break the tool
            return f"ERROR: No agent instance named '{destination}' exists."

        # Tag message with sender for agent-to-agent context
        tagged_message = f"[MESSAGE from {sender}]: {message}"

        # Enqueue outside the pool lock (enqueue_message has its own queue lock).
        # Safe for both ACTIVE and IDLE targets: enqueue_message self-locks and does
        # no state check; the agent is NOT started by this call.
        enqueue_steering_message(
            pool, destination, tagged_message,
            sender=sender, sender_kind=SENDER_KIND_AGENT)

        if is_idle_target:
            return (f"Message queued for idle agent '{destination}' "
                    '(sent to an idle agent (queued, not delivered)). '
                    'It will be delivered on their next explicit start.')

        return f"Message sent successfully to '{destination}'. It will be delivered on their next turn."


async def _put_stream_update(queue, event):
    """Helper: put event on queue, drop if full."""
    try:
        await asyncio.wait_for(queue.put(event), timeout=1.0)
    except asyncio.TimeoutError:
        pass  # Drop message if queue is full (non-critical notification)
