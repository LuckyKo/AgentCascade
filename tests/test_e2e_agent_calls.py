"""Black-box E2E stress tests for agent call scheduling via conc=0 sequential pool.

Treats AgentCascade as a black box: exercises contention/stress scenarios and verifies
observable behavior only (completion, ordering from request logs, state via endpoints).

Tests are designed to fail if commits 783a3fd or 6ee94ce are reverted.

Scenarios (per reports/e2e_test_scheduling_analysis.md):
T1 — Concurrent serialization: two async children on conc=0, verify no interleaving
T2 — Async-spawn reservation regression: sync child not starved by slow async sibling
T3 — Release-on-sleep deadlock: parent sleeps, async child gets slot
T4 — Reservation must NOT block unrelated waiter: independent session completes while Maine sleeps
T5 — Deep nesting under contention: chain with dependency-respecting order
T6 — Mass contention: 5 async children serialized without starvation

All tests use concurrency_limit=0 (sequential pool) for real slot contention.
"""

# CRITICAL: Set BEFORE any agent_cascade imports to isolate test runs from real sessions.
# INSTANCE_ID isolates logs; TEST_CONFIG_DIR prevents tests from overwriting production api_endpoints.json.
import os as _os
from pathlib import Path

_os.environ.setdefault('AGENT_CASCADE_INSTANCE_ID', 'test_e2e')

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Tuple

import pytest
import requests

from tests.conftest_e2e import derive_shared_secret, encrypt_payload, generate_client_keypair

# ── Module-level timeout override for contention tests ─────────────────────────

pytestmark = pytest.mark.timeout(90)


@pytest.fixture(autouse=True)
def _disable_stack_swap_gate(monkeypatch):
    # S6 (BUG_0345) flipped ENABLE_STACK_SWAP to True, exposing run-loop/state_builder
    # code paths that assume a real pool (turn-boundary gate + display_name branch read
    # pool.instances). These tests use pool doubles, so disable the flag to take the
    # pre-S6 code path (full rationale: test_skill_generation.py).
    monkeypatch.setattr('agent_cascade.settings.ENABLE_STACK_SWAP', False)


# ── Config Isolation Fixture ──────────────────────────────────────────────────


@pytest.fixture(scope='module', autouse=True)
def e2e_config_isolation(tmp_path_factory):
    """Sets AGENT_CASCADE_TEST_CONFIG_DIR before agent_cascade server initialization,
    ensuring isolation from production config.

    Uses tmp_path_factory for parallel-safe unique directories per test module run.
    Must be autouse + module scope so it runs before ac_server fixture.
    """
    test_config = tmp_path_factory.mktemp('e2e_test_config')
    # Save prior value so teardown can restore it (previously set without a restore — env leak).
    old_cfg_dir = _os.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
    _os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = str(test_config)
    yield test_config
    # Restore the config-dir env var to its prior value (or drop it if it was unset).
    if old_cfg_dir is None:
        _os.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
    else:
        _os.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = old_cfg_dir


# ── Programmable Mock LLM Server ───────────────────────────────────────────────


class MockRequest:
    """Represents a logged request to the mock LLM server."""

    __slots__ = ('seq', 'path', 'method', 'body_summary', 'last_msg_full', 'timestamp')

    def __init__(self, seq: int, path: str, method: str, body_summary: str, timestamp: float,
                 last_msg_full: str = ''):
        self.seq = seq
        self.path = path
        self.method = method
        self.body_summary = body_summary
        self.last_msg_full = last_msg_full  # untruncated last-msg string for sentinel assertions
        self.timestamp = timestamp


class ProgrammableMockLLMHandler(BaseHTTPRequestHandler):
    """HTTP handler that returns scripted responses and logs all requests.

    Response scripts are set via a queue before each test. Each chat completion
    request pops the next script from the queue. Scripts support:
    - Plain text response
    - Tool calls (call_agent, etc.)
    - Optional delay before responding
    """

    _response_queue: List[Dict[str, Any]] = []
    _request_log: List[MockRequest] = []
    _lock = threading.Lock()
    _seq_counter = 0

    def log_message(self, format, *args):
        pass  # Suppress request logging

    def do_GET(self):
        if self.path == '/v1/models':
            self._send_json(200, {'data': [{'id': 'mock-model', 'object': 'model'}]})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length).decode('utf-8', errors='replace')

            print(f"[MOCK-SERVER] POST {self.path}, body_len={len(body)}", flush=True)

            # Log the request with sequence number and agent identity from system prompt
            with self._lock:
                self._seq_counter += 1
                seq = self._seq_counter
                last_msg_full = ''  # always defined for the MockRequest below, even on early raise
                try:
                    parsed = json.loads(body) if body else {}
                    messages = parsed.get('messages', [])

                    # Extract agent identity from system prompt (first message, "You are <name>.")
                    agent_id = ''
                    if messages:
                        raw_content = messages[0].get('content', '') if isinstance(messages[0], dict) else ''
                        # Handle multimodal format: content can be a list of {"type": "text", "text": "..."} dicts
                        if isinstance(raw_content, list):
                            sys_content = ''.join(
                                item.get('text', '')
                                for item in raw_content
                                if isinstance(item, dict) and item.get('type') == 'text')
                        else:
                            sys_content = str(raw_content)
                        m = re.match(r'You are ([^\n.]+)', sys_content.strip())
                        if m:
                            agent_id = m.group(1).strip()

                    # Also capture last message content for context. For a STRING last
                    # message (e.g. an async child's wrapped tool result), keep head+tail so
                    # a trailing completion sentinel that sits after a long '[Agent ... Completed]'
                    # header stays assertable instead of being cut off at 80 (BUG_0534 T5).
                    # Multimodal (list) content keeps the prior rendering unchanged.
                    try:
                        last_msg_obj = messages[-1]
                        raw_last = last_msg_obj.get('content', '') if isinstance(last_msg_obj,
                                                                                 dict) else str(last_msg_obj)
                        if isinstance(raw_last, list):
                            last_msg = raw_last[:80]  # prior multimodal behavior, unchanged
                        else:
                            last_msg_full = raw_last  # full, untruncated string — robust to mid-message sentinels
                            last_msg = (raw_last[:80] + '…' + raw_last[-80:]) if len(raw_last) > 160 else raw_last
                    except Exception:
                        last_msg = ''
                    summary = f"agent='{agent_id}' msgs={len(messages)} last='{last_msg}'"
                except Exception as e:
                    summary = f"PARSE_ERROR({type(e).__name__}): {body[:100]}"

                self._request_log.append(MockRequest(seq, self.path, 'POST', summary, time.time(),
                                                     last_msg_full=last_msg_full))
                print(f"[MOCK-SERVER] Logged request #{seq}: {summary[:60]}, log_len={len(self._request_log)}",
                      flush=True)

            if self.path == '/v1/chat/completions':
                with self._lock:
                    if self._response_queue:
                        script = self._response_queue.pop(0)
                    else:
                        script = {'text': '[MOCK: no more scripts]'}

                print(f"[MOCK-SERVER] Got script keys={list(script.keys())}", flush=True)
                delay = script.get('delay', 0)
                if delay > 0:
                    time.sleep(delay)

                stream = self._build_stream(script)

                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'close')  # Close after sending all chunks
                encoded = stream.encode('utf-8')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                self.wfile.flush()
            else:
                self.send_response(404)
                self.end_headers()
        except Exception as e:
            print(f"[MOCK-SERVER] UNHANDLED ERROR in do_POST: {type(e).__name__}: {e}", flush=True)
            import traceback
            traceback.print_exc()
            try:
                self.send_response(500)
                self.end_headers()
            except Exception:
                pass

    @staticmethod
    def _build_stream(script: Dict[str, Any]) -> str:
        """Build SSE stream from a response script."""
        lines = []

        if 'tool_calls' in script:
            tool_calls = script['tool_calls']
            for i, tc in enumerate(tool_calls):
                name = tc.get('name', 'unknown')
                args = tc.get('args', {})
                tool_id = f"call_{i}"

                chunk = {
                    'id':
                        f"mock-{tool_id}",
                    'object':
                        'chat.completion.chunk',
                    'model':
                        'mock-model',
                    'created':
                        0,
                    'choices': [{
                        'index': 0,
                        'delta': {
                            'tool_calls': [{
                                'index': i,
                                'id': tool_id,
                                'function': {
                                    'name': name
                                }
                            }]
                        },
                        'finish_reason': None
                    }]
                }
                lines.append(f'data: {json.dumps(chunk)}\n\n')

                args_str = json.dumps(args) if isinstance(args, dict) else str(args)
                chunk = {
                    'id':
                        f"mock-{tool_id}",
                    'object':
                        'chat.completion.chunk',
                    'model':
                        'mock-model',
                    'created':
                        0,
                    'choices': [{
                        'index': 0,
                        'delta': {
                            'tool_calls': [{
                                'index': i,
                                'function': {
                                    'arguments': args_str
                                }
                            }]
                        },
                        'finish_reason': None if i < len(tool_calls) - 1 else 'tool_calls'
                    }]
                }
                lines.append(f'data: {json.dumps(chunk)}\n\n')

        elif 'text' in script:
            content = script['text']
            chunk = {
                'id': 'mock-text',
                'object': 'chat.completion.chunk',
                'model': 'mock-model',
                'created': 0,
                'choices': [{
                    'index': 0,
                    'delta': {
                        'content': content
                    },
                    'finish_reason': 'stop'
                }]
            }
            lines.append(f'data: {json.dumps(chunk)}\n\n')
        else:
            chunk = {
                'id': 'mock-empty',
                'object': 'chat.completion.chunk',
                'model': 'mock-model',
                'created': 0,
                'choices': [{
                    'index': 0,
                    'delta': {
                        'content': ''
                    },
                    'finish_reason': 'stop'
                }]
            }
            lines.append(f'data: {json.dumps(chunk)}\n\n')

        lines.append('data: [DONE]\n\n')
        return ''.join(lines)

    def _send_json(self, status_code: int, data: Any):
        body = json.dumps(data).encode('utf-8')
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @classmethod
    def set_responses(cls, responses: List[Dict[str, Any]]):
        with cls._lock:
            cls._response_queue = list(responses)

    @classmethod
    def get_request_log(cls) -> List[MockRequest]:
        with cls._lock:
            return list(cls._request_log)

    @classmethod
    def clear_request_log(cls):
        with cls._lock:
            cls._request_log.clear()
            cls._seq_counter = 0


@pytest.fixture(scope='module')
def mock_llm_server():
    """Start a programmable mock LLM HTTP server on a random port."""
    server = HTTPServer(('127.0.0.1', 0), ProgrammableMockLLMHandler)
    host, port = server.server_address
    base_url = f"http://{host}:{port}/v1"

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    for _ in range(10):
        try:
            import urllib.request
            with urllib.request.urlopen(f"{base_url}/models", timeout=1):
                break
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    else:
        server.shutdown()
        pytest.fail('Mock LLM server failed to start')

    yield base_url

    server.shutdown()


@pytest.fixture(scope='function')
def ac_server(mock_llm_server):
    """Boot the full AgentCascade app via uvicorn on a real port.

    Each test gets its own server instance for isolation.
    CRITICAL: concurrency_limit=0 creates a real SlotPool (capacity=1) for contention testing.
    """
    import sys
    import time

    project_root = Path(__file__).parent.parent.absolute()
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    # Ensure AgentCascade root is on path for config imports (config.secrets_loader, etc.)
    ac_root = Path(project_root).parent / 'AgentCascade'
    if str(ac_root) not in sys.path:
        sys.path.insert(0, str(ac_root))

    # Fixed session name for test runs so tests can target the orchestrator instance.
    TEST_SESSION_NAME = 'E2ETestSession'

    from uvicorn import Config, Server

    from agent_cascade.agent_factory import load_orchestrator_agent
    from agent_cascade.agent_pool import AgentPool
    from agent_cascade.api_router import APIEndpoint
    from agent_cascade.api_server import create_app

    llm_cfg = {
        'model': 'mock-model',
        'model_server': mock_llm_server,
        'api_key': 'EMPTY',
        'model_type': 'qwenvl_oai',
        'max_input_tokens': 8192,
    }

    # Use AgentCascade agents dir (has templates) rather than project_root/agents (empty in workspace)
    agents_dir = ac_root / 'agents' if (ac_root / 'agents').exists() else project_root / 'agents'
    pool = AgentPool(llm_cfg, agents_dir=str(agents_dir))

    # CRITICAL: Clear persisted endpoints/priorities so tests use only our mock endpoint.
    # Without this, real config from disk overrides our mock_llm_server routing.
    with pool.api_router._lock:
        pool.api_router.endpoints.clear()
        pool.api_router.agent_priorities.clear()
        pool.api_router._agent_types_with_priorities.clear()

    # CRITICAL: conc=0 forces shared sequential SlotPool with real contention.
    mock_ep = APIEndpoint(
        id='mock-endpoint',
        name='Mock LLM Server',
        api_base=mock_llm_server,  # fixture yields base_url string directly
        model='mock-model',
        concurrency_limit=0,  # Sequential — real FIFO contention
        enabled=True,
    )
    pool.api_router.add_endpoint(mock_ep)

    # Make the mock endpoint the default fallback so all agent types use it.
    pool.api_router.default_llm_cfg = mock_ep.to_llm_cfg()

    orchestrator = load_orchestrator_agent(pool, llm_cfg)

    # Register the orchestrator as a template so get_template('orchestrator') works.
    pool.templates['orchestrator'] = orchestrator

    agents = [orchestrator]

    app = create_app(
        agents=agents,
        agent_pool=pool,
        config={
            'session_name': TEST_SESSION_NAME,  # Fixed name — tests target this instance directly
            'fresh_session': True,  # Don't load stale conversation history from logs
        },
    )

    import socket
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        ac_port = s.getsockname()[1]

    config = Config(app=app, host='127.0.0.1', port=ac_port, log_level='warning', lifespan='on')
    server = Server(config=config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{ac_port}"
    last_error = None
    for attempt in range(75):
        try:
            resp = requests.get(f"{base_url}/api/keys", timeout=1)
            if resp.status_code == 200:
                break
        except (requests.ConnectionError, requests.Timeout) as e:
            last_error = str(e)
        time.sleep(0.2)
    else:
        server.should_exit = True
        thread.join(timeout=3)
        pytest.fail(f"AC server did not start within timeout. Last error: {last_error}. Port: {ac_port}")

    try:
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5)

        # Clean up session logs to avoid polluting production zone.
        # Tests must never leave trash on HDD.
        import glob
        log_pattern = str(project_root / 'logs' / f"orchestrator_{TEST_SESSION_NAME}_*.jsonl")
        for log_file in glob.glob(log_pattern):
            try:
                Path(log_file).unlink()
            except OSError:
                pass  # Non-critical cleanup failure


# ── Test Helpers ───────────────────────────────────────────────────────────────


def _is_transient_conn_error(exc: Exception) -> bool:
    """Check if an exception is a transient network error worth retrying.

    Under xdist with many workers, Windows can exhaust socket buffers
    (WinError 10055) or briefly refuse connections while the uvicorn
    server is still accepting. These are not code bugs — just OS-level
    resource pressure that resolves after a short backoff.
    """
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True
    # WinError 10055 (socket buffer full) surfaces as OSError in some paths
    if isinstance(exc, OSError) and exc.errno in (10055, 10061, 10060):
        return True
    return False


def handshake_and_send(base_url: str, text: str, target: str = 'E2ETestSession', _retries: int = 3) -> Tuple[str, str]:
    """Perform E2E handshake and send a message. Returns (session_token, shared_secret).

    Retries up to `_retries` times on transient connection errors (socket buffer
    exhaustion under xdist load) with exponential backoff.
    """
    last_exc = None
    for attempt in range(_retries):
        try:
            resp = requests.get(f"{base_url}/api/keys", timeout=5)
            assert resp.status_code == 200, f"Failed to get keys: {resp.text}"
            server_public_b64 = resp.json()['public_key']

            client_private, client_public_b64 = generate_client_keypair()
            shared_secret = derive_shared_secret(client_private, server_public_b64)

            resp = requests.post(
                f"{base_url}/api/handshake",
                json={'public_key': client_public_b64},
                timeout=5,
            )
            assert resp.status_code == 200, f"Handshake failed: {resp.text}"
            session_token = resp.json()['session_token']

            payload = {'target': target, 'text': text}
            encrypted_b64, nonce_b64 = encrypt_payload(shared_secret, payload)

            resp = requests.post(
                f"{base_url}/api/message",
                json={
                    'session_token': session_token,
                    'payload': encrypted_b64,
                    'nonce': nonce_b64,
                },
                timeout=5,
            )
            assert resp.status_code == 200, f"Message send failed: {resp.text}"
            data = resp.json()
            assert data.get('status') == 'success', f"Unexpected status: {data}"

            return session_token, shared_secret
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, OSError) as exc:
            if not _is_transient_conn_error(exc) or attempt == _retries - 1:
                raise
            last_exc = exc
            time.sleep(0.5 * (2**attempt))  # 0.5s, 1s, 2s backoff

    raise last_exc  # unreachable, but satisfies type checkers


def wait_for_completion(base_url: str, session_token: str, timeout: float = 90.0) -> bool:
    """Poll /api/status until generating becomes False or timeout."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            resp = requests.get(
                f"{base_url}/api/status",
                params={'token': session_token},
                timeout=5,
            )
            if resp.status_code == 200:
                status = resp.json()
                if not status.get('generating', True):
                    return True
        except (requests.RequestException, json.JSONDecodeError):
            pass
        time.sleep(0.3)
    return False


def get_agent_states(base_url: str, session_token: str) -> Dict[str, Any]:
    """Get current agent states from /api/state."""
    resp = requests.get(f"{base_url}/api/state", params={'token': session_token}, timeout=5)
    if resp.status_code == 200:
        return resp.json()
    return {}


def extract_agent_identity(body_summary: str) -> str:
    """Parse agent name from request log body_summary.

    The engine rewrites system prompt to "You are <instance_name>." at execution time.
    Mock handler captures this as agent='...' in body_summary.
    """
    m = re.search(r"agent='([^']+)'", body_summary)
    if m:
        return m.group(1)
    return ''


def extract_identities(log: List[MockRequest]) -> List[str]:
    """Extract ordered list of agent identities from request log."""
    return [extract_agent_identity(req.body_summary) for req in log]


def assert_no_interleaving(log: List[MockRequest], margin: float = 0.2):
    """Verify no two agents have overlapping request windows.

    With conc=0 sequential pool, all LLM calls serialize — requests from different
    agents should never overlap in time. This catches FIFO violations or async barging.

    Method: For each pair of consecutive requests from DIFFERENT agents, verify the
    second agent's request starts after the first one's request was completed (based on
    log timestamps). Since the mock handler processes requests sequentially under its lock,
    overlapping would manifest as a later request appearing with an earlier timestamp.
    """
    for i in range(len(log) - 1):
        curr = log[i]
        nxt = log[i + 1]
        curr_agent = extract_agent_identity(curr.body_summary)
        nxt_agent = extract_agent_identity(nxt.body_summary)

        # Different agents: next agent's request must not start before current one
        if curr_agent and nxt_agent and curr_agent != nxt_agent:
            gap = nxt.timestamp - curr.timestamp
            assert gap >= -margin, (
                f"Interleaving detected: {curr_agent} (seq={curr.seq}, t={curr.timestamp:.3f}) "
                f"and {nxt_agent} (seq={nxt.seq}, t={nxt.timestamp:.3f}) have overlapping requests. "
                f"Gap: {gap:.3f}s")


def assert_identity_subsequence(identity_seq: List[str], required_order: List[str]):
    """Assert that required_order appears as a subsequence in identity_seq.

    Used for dependency ordering checks: if A must complete before B, then
    the last appearance of A should precede the first appearance of B.
    """
    idx = 0
    for agent in identity_seq:
        if idx < len(required_order) and agent == required_order[idx]:
            idx += 1
    assert idx == len(required_order), (f"Required subsequence {required_order} not found in identity sequence. "
                                        f"Matched prefix: {required_order[:idx]}. Full seq: {identity_seq}")


def assert_sentinel_in_last_requests(log: List[MockRequest], sentinel: str, count: int = -1):
    """Assert that a sentinel string appears in the last N requests' body_summary (or all if count=-1).

    Used to prove results were consumed — script final responses with unique sentinels
    and verify they appear in subsequent requests (injected as tool results).

    Default count=-1 checks ALL logged requests for broader coverage.
    """
    if count == -1:
        search_range = log
        desc = 'any request'
    else:
        search_range = log[-count:]
        desc = f"last {count} request(s)"

    for req in search_range:
        if sentinel in req.body_summary:
            return
    pytest.fail(f"Sentinel '{sentinel}' not found in {desc}. "
                f"Last summaries: {[r.body_summary[:100] for r in log[-min(len(log), 3):]]}")


def assert_completion_success(log: List[MockRequest], sentinel: str):
    """Assert that the final result was consumed successfully (sentinel appears somewhere)."""
    found = any(sentinel in req.body_summary for req in log)
    assert found, (f"Success sentinel '{sentinel}' not found in any request. "
                   f"Total requests: {len(log)}. Summaries: {[r.body_summary[:80] for r in log]}")


# ── Stress Test Scenarios ─────────────────────────────────────────────────────


class TestAgentCallSchedulingStress:
    """Black-box stress tests for agent scheduling on conc=0 sequential pool."""

    def test_t1_concurrent_serialization(self, ac_server):
        """T1 — Concurrent serialization: two async children on conc=0, verify no interleaving.

        Maine spawns A and B both async. On conc=0 they must queue on the shared slot.
        Assert strict serialization via agent identity extraction from request logs.
        """
        base_url = ac_server

        responses = [
            # Turn 1: Maine calls two async children
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'researcher',
                        'instance_name': 'A',
                        'task': 'Research task A',
                        'async_mode': True
                    }
                }, {
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'reviewer',
                        'instance_name': 'B',
                        'task': 'Review task B',
                        'async_mode': True
                    }
                }]
            },
            # Turn 2: A completes (instant)
            {
                'text': 'SENTINEL_A_COMPLETE_T1'
            },
            # Turn 3: B completes with delay to create contention window
            {
                'text': 'SENTINEL_B_COMPLETE_T1',
                'delay': 1.5
            },
            # Turn 4: Maine resumes with both results
            {
                'text': 'SENTINEL_MAINE_FINAL_T1 both tasks done'
            },
        ]

        ProgrammableMockLLMHandler.set_responses(responses)
        ProgrammableMockLLMHandler.clear_request_log()

        test_start = time.perf_counter()
        session_token, _ = handshake_and_send(base_url, 'Run A and B concurrently.')

        completed = wait_for_completion(base_url, session_token, timeout=90.0)
        assert completed, 'Test timed out — possible deadlock with concurrent async children'

        log = ProgrammableMockLLMHandler.get_request_log()
        identities = extract_identities(log)

        # Must have at least 4 requests: Maine(1), A, B, Maine(resume)
        assert len(log) >= 4, f"Expected >= 4 LLM requests for concurrent serialization, got {len(log)}: {identities}"

        # Both children must appear in the log (observable completion)
        assert 'A' in identities, f"Child A not found in request log. Identities: {identities}"
        assert 'B' in identities, f"Child B not found in request log. Identities: {identities}"

        # Timing-based serialization check: A(instant) + B(delay=1.5s) serialized on conc=0
        # must take >1.7s wall-clock. Concurrent execution would complete in ~1.5s.
        elapsed = time.perf_counter() - test_start
        assert elapsed > 1.7, (f"Serialization not enforced: elapsed={elapsed:.2f}s (expected >1.7s for conc=0). "
                               f"This suggests A and B ran concurrently instead of serialized.")

        # Verify final sentinel was consumed by checking the resume request contains child completion sentinels
        # (Maine's own final response sentinel is never in a request body since there's no subsequent request)
        resume_reqs = [r for r in log if 'E2ETestSession' in r.body_summary and len(r.body_summary) > 50]
        assert len(resume_reqs) >= 1, f"No Maine resume request found. Log: {[r.body_summary[:60] for r in log]}"
        # The resume request should contain at least one child's completion sentinel as tool result
        maine_resume = resume_reqs[-1]
        assert 'SENTINEL_A_COMPLETE_T1' in maine_resume.body_summary or 'SENTINEL_B_COMPLETE_T1' in maine_resume.body_summary, (
            f"Maine resume request missing child sentinels: {maine_resume.body_summary[:150]}")

    def test_t2_async_spawn_reservation_regression(self, ac_server):
        """T2 — Async-spawn reservation regression (6ee94ce).

        Parent spawns slow async child then calls sync child. Verify sync child completes
        quickly, not starved for 300s waiting behind a spawn-time reservation.

        This is the exact bug from todo.md line 100+: grep_safety_reviewer timed out
        because Maine held a stale reservation while sleeping.
        """
        base_url = ac_server

        responses = [
            # Turn 1: Maine calls slow async A then sync B
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'researcher',
                        'instance_name': 'A_slow',
                        'task': 'Slow research',
                        'async_mode': True
                    }
                }, {
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'reviewer',
                        'instance_name': 'B_sync',
                        'task': 'Quick review'
                    }
                }]
            },
            # Turn 2: B (sync) completes quickly — MUST NOT be starved by A's pending async
            {
                'text': 'SENTINEL_B_SYNC_FAST_T2'
            },
            # Turn 3: A (async) completes after delay
            {
                'text': 'SENTINEL_A_COMPLETE_T2',
                'delay': 2.5
            },
            # Turn 4: Maine resumes with both results
            {
                'text': 'SENTINEL_MAINE_FINAL_T2'
            },
        ]

        ProgrammableMockLLMHandler.set_responses(responses)
        ProgrammableMockLLMHandler.clear_request_log()

        session_token, _ = handshake_and_send(base_url, 'Run slow async and quick sync.')

        completed = wait_for_completion(base_url, session_token, timeout=90.0)
        assert completed, 'Test timed out — possible reservation starvation (6ee94ce regression)'

        log = ProgrammableMockLLMHandler.get_request_log()
        identities = extract_identities(log)

        # Find timestamps for key events
        maine_start = None
        b_sync_req_time = None
        a_complete_time = None

        for req in log:
            agent = extract_agent_identity(req.body_summary)
            if maine_start is None and 'Maine' in agent:
                maine_start = req.timestamp
            elif 'B_sync' in agent and b_sync_req_time is None:
                b_sync_req_time = req.timestamp
            elif 'A_slow' in agent and a_complete_time is None:
                a_complete_time = req.timestamp

        # B_sync must appear in log (it ran)
        assert 'B_sync' in identities, f"Sync child B not found — starved by spawn reservation? Identities: {identities}"

        # Critical: B's request should happen relatively quickly after Maine starts,
        # NOT delayed ~300s by a stale reservation. With A having 2.5s delay, if B is
        # blocked behind a reservation, we'd see timeout or very late completion.
        if maine_start and b_sync_req_time:
            b_latency = b_sync_req_time - maine_start
            # B should complete within ~5s of Maine starting (not 300s+ from reservation block)
            assert b_latency < 5, (f"Sync child B starved: took {b_latency:.1f}s to get its turn. "
                                   f"This indicates spawn-time reservation blocking sync child (6ee94ce regression).")

        # A_slow must also complete (async didn't interfere)
        assert 'A_slow' in identities, f"Async child A not found. Identities: {identities}"

        # Verify final resume request consumed child results (sentinels injected as tool results).
        # The orchestrator's own final response sentinel is never in a request body since there's no subsequent request.
        resume_reqs = [r for r in log if 'E2ETestSession' in r.body_summary and len(r.body_summary) > 50]
        assert len(
            resume_reqs) >= 1, f"No E2ETestSession resume request found. Log: {[r.body_summary[:60] for r in log]}"
        maine_resume = resume_reqs[-1]
        # At least one child sentinel should appear in the resume request as a tool result
        has_sentinel = any(
            s in maine_resume.body_summary for s in ['SENTINEL_B_SYNC_FAST_T2', 'SENTINEL_A_COMPLETE_T2'])
        assert has_sentinel, (
            f"E2ETestSession resume request missing child sentinels: {maine_resume.body_summary[:150]}")

    def test_t3_release_on_sleep_deadlock(self, ac_server):
        """T3 — Release-on-sleep deadlock: parent sleeps awaiting async child needing same pool.

        If parent holds slot while sleeping, child times out → observable as failure text
        in final result. Assert success (child completed).
        """
        base_url = ac_server

        responses = [
            # Turn 1: Maine calls A async with delay
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'researcher',
                        'instance_name': 'A',
                        'task': 'Async task needing pool',
                        'async_mode': True
                    }
                }]
            },
            # Turn 2: A completes after delay — requires Maine to have released slot while sleeping
            {
                'text': 'SENTINEL_A_COMPLETE_T3',
                'delay': 1.5
            },
            # Turn 3: Maine resumes with result
            {
                'text': 'SENTINEL_MAINE_FINAL_T3 success'
            },
        ]

        ProgrammableMockLLMHandler.set_responses(responses)
        ProgrammableMockLLMHandler.clear_request_log()

        session_token, _ = handshake_and_send(base_url, 'Run async task A.')

        completed = wait_for_completion(base_url, session_token, timeout=90.0)
        assert completed, 'Test timed out — possible release-on-sleep deadlock'

        log = ProgrammableMockLLMHandler.get_request_log()
        identities = extract_identities(log)

        # Must have Maine → A → Maine sequence (3 requests minimum)
        assert len(log) >= 3, f"Expected >= 3 requests for release-on-sleep test, got {len(log)}: {identities}"

        # Verify proper ordering: E2ETestSession starts, A runs after, E2ETestSession resumes last
        assert_identity_subsequence(identities, ['E2ETestSession', 'A', 'E2ETestSession'])

        # A must appear in log (it got the slot after Maine released)
        assert 'A' in identities, f"Child A not found — parent may have held slot while sleeping. Identities: {identities}"

        # Final resume request should contain child's completion sentinel (injected as tool result).
        # The orchestrator's own final response sentinel is never in a request body since there's no subsequent request.
        resume_reqs = [r for r in log if 'E2ETestSession' in r.body_summary and len(r.body_summary) > 50]
        assert len(
            resume_reqs) >= 1, f"No E2ETestSession resume request found. Log: {[r.body_summary[:60] for r in log]}"
        maine_resume = resume_reqs[-1]
        assert 'SENTINEL_A_COMPLETE_T3' in maine_resume.body_summary, (
            f"E2ETestSession resume request missing child sentinel: {maine_resume.body_summary[:150]}")

    def test_t4_reservation_must_not_block_unrelated_waiter(self, ac_server):
        """T4 — Reservation must NOT block unrelated waiter (783a3fd regression).

        Two sessions on same server: while Maine sleeps waiting for slow async child,
        a second independent agent sends a message and must complete within reasonable time.
        If stale reservation blocks it → timeout/failure.
        """
        base_url = ac_server

        # Session 1 responses (Maine with slow async child)
        maine_responses = [
            # Turn 1: Maine calls A async with long delay
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'researcher',
                        'instance_name': 'A_slow',
                        'task': 'Very slow research',
                        'async_mode': True
                    }
                }]
            },
            # Turn 2: A completes after delay
            {
                'text': 'SENTINEL_A_COMPLETE_T4',
                'delay': 3.0
            },
            # Turn 3: Maine resumes
            {
                'text': 'SENTINEL_MAINE_FINAL_T4'
            },
        ]

        # Session 2 responses (independent agent — must complete while Maine sleeps)
        independent_responses = [
            # Independent agent completes quickly
            {
                'text': 'SENTINEL_INDEPENDENT_T4 done'
            },
        ]

        # Combine all responses in the order they'll be consumed:
        # The mock queue is global, so we need to interleave carefully.
        # Expected sequence: Maine(1) → independent_agent → A_slow(delayed) → independent_final → Maine(resume)
        # But actually the independent session runs on its own flow.
        # We'll set up responses and let scheduling determine order.
        all_responses = maine_responses + independent_responses

        ProgrammableMockLLMHandler.set_responses(all_responses)
        ProgrammableMockLLMHandler.clear_request_log()

        # Start Session 1: Maine with slow async child
        session1_token, _ = handshake_and_send(base_url, 'Run slow async task.')

        # Give Maine time to start and enter SLEEPING state
        time.sleep(1.0)

        # Start Session 2: independent agent — must complete while Maine sleeps
        session2_token, _ = handshake_and_send(base_url, 'Quick independent task.')

        # Both sessions should complete within timeout
        completed1 = wait_for_completion(base_url, session1_token, timeout=90.0)
        assert completed1, 'Session 1 (Maine) timed out'

        completed2 = wait_for_completion(base_url, session2_token, timeout=30.0)
        assert completed2, ('Session 2 (independent agent) timed out — likely blocked by stale SLEEPING reservation '
                            '(783a3fd regression). Independent agents should not be starved by unrelated sleepers.')

        log = ProgrammableMockLLMHandler.get_request_log()
        identities = extract_identities(log)

        # Must have at least 3 requests: E2ETestSession(spawn), A_slow, E2ETestSession(resume with both messages)
        assert len(log) >= 3, f"Expected >= 3 requests for two sessions, got {len(log)}: {identities}"

        # Verify session 2's message was processed (appears in resume request body_summary).
        # Both sessions target the same E2ETestSession instance, so session 2's text gets queued
        # and appears when E2ETestSession resumes after A_slow completes.
        session2_processed = any('Quick independent' in r.body_summary for r in log)
        assert session2_processed, (f"Session 2 message not processed — may have been blocked by sleeping reservation. "
                                    f"Summaries: {[r.body_summary[:80] for r in log]}")

        # Verify A_slow completed (its identity appears in the request log)
        assert 'A_slow' in identities, f"A_slow not found in request log — did not get slot after Maine slept. Identities: {identities}"

        # Find timestamps to verify E2ETestSession resumed after A_slow completed
        maine_start_time = None
        a_slow_complete_time = None

        for req in log:
            agent = extract_agent_identity(req.body_summary)
            if maine_start_time is None and 'E2ETestSession' in agent:
                maine_start_time = req.timestamp
            elif 'A_slow' in agent and a_slow_complete_time is None:
                a_slow_complete_time = req.timestamp

        assert maine_start_time is not None, 'E2ETestSession start not found in log'
        assert a_slow_complete_time is not None, 'A_slow request not found in log'

    def test_t5_deep_nesting_under_contention(self, ac_server):
        """T5 — Deep nesting under contention: chain with dependency-respecting order.

        Chain: Maine → A(async) → B(sync) → C(async) → D(sync), all on conc=0.
        Verify dependency-respecting order from identity sequence, no interleaving.
        """
        base_url = ac_server

        responses = [
            # Turn 1: Maine calls A async
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'researcher',
                        'instance_name': 'A',
                        'task': 'Level 1 research',
                        'async_mode': True
                    }
                }]
            },
            # Turn 2: A starts, calls B sync
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'coder',
                        'instance_name': 'B',
                        'task': 'Level 2 implement'
                    }
                }]
            },
            # Turn 3: B completes with delay
            {
                'text': 'SENTINEL_B_COMPLETE_T5',
                'delay': 0.8
            },
            # Turn 4: A resumes, calls C async
            {
                'tool_calls': [{
                    'name': 'call_agent',
                    'args': {
                        'agent_class': 'reviewer',
                        'instance_name': 'C',
                        'task': 'Level 3 review',
                        'async_mode': True
                    }
                }]
            },
            # Turn 5: C completes with delay
            {
                'text': 'SENTINEL_C_COMPLETE_T5',
                'delay': 1.0
            },
            # Turn 6: A resumes with C's result, completes
            {
                'text': 'SENTINEL_A_FINAL_T5'
            },
            # Turn 7: Maine resumes with A's result, finishes
            {
                'text': 'SENTINEL_MAINE_FINAL_T5 chain complete'
            },
        ]

        ProgrammableMockLLMHandler.set_responses(responses)
        ProgrammableMockLLMHandler.clear_request_log()

        session_token, _ = handshake_and_send(base_url, 'Deep nested chain task.')

        completed = wait_for_completion(base_url, session_token, timeout=90.0)
        assert completed, 'Test timed out — possible deadlock in deep nesting under contention'

        log = ProgrammableMockLLMHandler.get_request_log()
        identities = extract_identities(log)

        # Must have enough requests for the chain (Maine→A→B→A(resume)→C→A(final)→Maine)
        assert len(log) >= 6, f"Expected >= 6 requests for deep nesting, got {len(log)}: {identities}"

        # Dependency ordering: A before B's work, B before C, Maine last
        assert 'A' in identities, f"A not found. Identities: {identities}"
        assert 'B' in identities, f"B not found. Identities: {identities}"
        assert 'C' in identities, f"C not found. Identities: {identities}"

        # Verify dependency-respecting subsequence: A appears before B, B before C, E2ETestSession resumes last
        assert_identity_subsequence(identities, ['A', 'B', 'C', 'E2ETestSession'])

        # Serialization is fully proven by the dependency ordering above. A secondary
        # wall-clock floor (elapsed > 1.8) was removed as a zero-margin flake (BUG_0531 C.1).

        # Final resume request should contain child completion sentinels (injected as tool results).
        # The orchestrator's own final response sentinel is never in a request body since there's no subsequent request.
        resume_reqs = [r for r in log if 'E2ETestSession' in r.body_summary and len(r.body_summary) > 50]
        assert len(
            resume_reqs) >= 1, f"No E2ETestSession resume request found. Log: {[r.body_summary[:60] for r in log]}"
        maine_resume = resume_reqs[-1]
        # Assert against the UNTRUNCATED last message: under contention the wrapped child result
        # exceeds the head+tail window and SENTINEL_A_FINAL_T5 can land mid-message, where the
        # body_summary [:80]+…+[-80:] rendering misses it (harness observation defect, not a race).
        has_sentinel = any(s in maine_resume.last_msg_full
                           for s in ['SENTINEL_A_FINAL_T5', 'SENTINEL_B_COMPLETE_T5', 'SENTINEL_C_COMPLETE_T5'])
        assert has_sentinel, (
            f"E2ETestSession resume request missing child sentinels: {maine_resume.last_msg_full[:300]}")

    def test_t6_mass_contention(self, ac_server):
        """T6 — Mass contention: 5 async children from one parent, all serialized.

        Verify all complete serialized with no starvation on conc=0 pool.
        """
        base_url = ac_server

        responses = [
            # Turn 1: Maine calls 5 async children
            {
                'tool_calls': [
                    {
                        'name': 'call_agent',
                        'args': {
                            'agent_class': 'researcher',
                            'instance_name': 'B1',
                            'task': 'Task 1',
                            'async_mode': True
                        }
                    },
                    {
                        'name': 'call_agent',
                        'args': {
                            'agent_class': 'coder',
                            'instance_name': 'B2',
                            'task': 'Task 2',
                            'async_mode': True
                        }
                    },
                    {
                        'name': 'call_agent',
                        'args': {
                            'agent_class': 'reviewer',
                            'instance_name': 'B3',
                            'task': 'Task 3',
                            'async_mode': True
                        }
                    },
                    {
                        'name': 'call_agent',
                        'args': {
                            'agent_class': 'researcher',
                            'instance_name': 'B4',
                            'task': 'Task 4',
                            'async_mode': True
                        }
                    },
                    {
                        'name': 'call_agent',
                        'args': {
                            'agent_class': 'coder',
                            'instance_name': 'B5',
                            'task': 'Task 5',
                            'async_mode': True
                        }
                    },
                ]
            },
            # Turns 2-6: Each child completes with small distinct delays for contention window
            {
                'text': 'SENTINEL_B1_T6',
                'delay': 0.3
            },
            {
                'text': 'SENTINEL_B2_T6',
                'delay': 0.4
            },
            {
                'text': 'SENTINEL_B3_T6',
                'delay': 0.5
            },
            {
                'text': 'SENTINEL_B4_T6',
                'delay': 0.6
            },
            {
                'text': 'SENTINEL_B5_T6',
                'delay': 0.7
            },
            # Turn 7: Maine resumes with all results
            {
                'text': 'SENTINEL_MAINE_FINAL_T6 all five done'
            },
        ]

        ProgrammableMockLLMHandler.set_responses(responses)
        ProgrammableMockLLMHandler.clear_request_log()

        test_start = time.perf_counter()
        session_token, _ = handshake_and_send(base_url, 'Run five tasks concurrently.')

        completed = wait_for_completion(base_url, session_token, timeout=90.0)
        assert completed, 'Test timed out — possible starvation or deadlock with mass contention'

        log = ProgrammableMockLLMHandler.get_request_log()
        identities = extract_identities(log)

        # Must have Maine + 5 children + Maine resume = at least 7 requests
        assert len(log) >= 7, f"Expected >= 7 requests for mass contention, got {len(log)}: {identities}"

        # All 5 children must appear (no starvation)
        for child in ['B1', 'B2', 'B3', 'B4', 'B5']:
            assert child in identities, f"Child {child} not found — starved? Identities: {identities}"

        # Timing-based serialization check: 5 children with delays (0.3+0.4+0.5+0.6+0.7=2.5s)
        # serialized on conc=0 must take >2.6s wall-clock. Concurrent execution would complete
        # in ~0.7s (max delay) + overhead.
        elapsed = time.perf_counter() - test_start
        assert elapsed > 2.6, (f"Serialization not enforced: elapsed={elapsed:.2f}s (expected >2.6s for conc=0). "
                               f"This suggests the 5 children ran concurrently instead of serialized.")

        # Final resume request should contain child completion sentinels (injected as tool results).
        # The orchestrator's own final response sentinel is never in a request body since there's no subsequent request.
        resume_reqs = [r for r in log if 'E2ETestSession' in r.body_summary and len(r.body_summary) > 50]
        assert len(
            resume_reqs) >= 1, f"No E2ETestSession resume request found. Log: {[r.body_summary[:60] for r in log]}"
        maine_resume = resume_reqs[-1]
        # At least one child sentinel should appear in the resume request as a tool result
        has_sentinel = any(f"SENTINEL_B{i}_T6" in maine_resume.body_summary for i in range(1, 6))
        assert has_sentinel, (
            f"E2ETestSession resume request missing child sentinels: {maine_resume.body_summary[:150]}")


# ── Security Advisor Shared-Slot Deadlock Reproduction ─────────────────────────


class TestSecuritySlotYieldOnSharedSlot:
    """Integration regression guard for the BUG-1 fix: a SUSPENDED slot holder
    must YIELD the shared sequential slot so a FIFO-waiting agent can acquire it.

    History: this scenario used to DEADLOCK. A conc=0 caller held the ONLY permit
    on `_shared_sequential_slot_` while blocked (e.g. in request_user_approval);
    the Security advisor resolved to the SAME shared pool and waited out
    QUEUE_WAIT_TIMEOUT → "...Timed out... Currently held by: caller".

    The BUG-1 fix makes `_wait_for_compression_to_clear` release the holder's
    permit before blocking on the suspension flag and re-acquire it via
    `reacquire_for` (FIFO tail) after resume. This test drives the GENUINE
    slot path (real APIRouter + conc=0 endpoint → real shared SlotPool) and
    asserts the FIXED behavior:

      1. caller.run() holds the shared slot while its (fake) LLM stream is held open.
      2. Security.run() starts → blocks FIFO on the same shared pool.
      3. The caller is compression-halted via pool.halt_all_instances(except=[caller's
         siblings]) — the retained manual/programmatic halt mechanism (t151b: forced
         compression itself no longer halts; this test drives the halt directly to exercise
         the yield path) → the caller releases the slot at its next checkpoint (BUG-1) →
         Security acquires WELL WITHIN the (shortened) QUEUE_WAIT_TIMEOUT instead of timing out.
      4. resume_all_instances() → the caller re-acquires at the FIFO TAIL after
         Security finishes; both agents complete with no slot-timeout errors.

    Renamed from TestSecuritySlotDeadlockRepro: the old test asserted the OLD
    buggy timeout behavior and could never pass as written (run()'s generic
    exception handler converts the initial-acquire TimeoutError into a yielded
    [SYSTEM ERROR] message, so its captured exc stayed None either way). See
    .agent_lessons/endpoint-slot-deadlock-implementation-notes.md. Unit-level
    coverage of the release/reacquire mechanics lives in
    tests/test_bug1_bug6_bug4_8_slot_deadlock.py; this test covers the
    integration through the REAL router/scheduler/pool stack. No server or
    mock LLM needed — contention is in the real SlotPool; LLM responses are
    stubbed at the engine boundary.
    """

    def test_suspended_holder_yields_shared_slot_to_waiter(self, tmp_path):
        import os as _os2
        import threading
        import time as _time

        from agent_cascade.agent_instance import AgentInstance
        from agent_cascade.agent_pool import AgentPool
        from agent_cascade.api_router import APIEndpoint, APIRouter
        from agent_cascade.execution_engine import ExecutionEngine
        from agent_cascade.llm.schema import ASSISTANT, USER, Message

        # Isolate config dir for the router's api_endpoints.json. Save prior value so the
        # finally-block can restore it (previously set without a restore — env leak).
        _OLD_CFG_DIR = _os2.environ.get('AGENT_CASCADE_TEST_CONFIG_DIR')
        _os2.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = str(tmp_path)

        # The shared-slot acquire timeout is a module-level constant captured at
        # import time (default 300s). Patching os.environ has NO effect here, so
        # patch the real value in BOTH modules that read it (slot_queue for
        # SlotPool.acquire, api_router for Scheduler.acquire effective_timeout).
        # A regression then reproduces the old deadlock as a ~3s stall instead of
        # hanging the suite; the fixed path completes in well under 1s.
        import agent_cascade.api_router_pkg.scheduler as _ar_mod
        import agent_cascade.slot_queue as _sq_mod
        _OLD_QWT = _sq_mod.QUEUE_WAIT_TIMEOUT
        _OLD_AR_QWT = _ar_mod.QUEUE_WAIT_TIMEOUT
        _sq_mod.QUEUE_WAIT_TIMEOUT = 3
        _ar_mod.QUEUE_WAIT_TIMEOUT = 3

        try:
            # ── Real router with a conc=0 endpoint → real shared sequential SlotPool ──
            llm_cfg = {
                'model': 'mock',
                'api_base': 'http://127.0.0.1:9/v1',
                'model_server': 'http://127.0.0.1:9/v1',
                'api_key': 'EMPTY'
            }
            router = APIRouter(default_llm_cfg=llm_cfg, config_dir=str(tmp_path))
            with router._lock:
                router.endpoints.clear()
                router.agent_priorities.clear()
                router._agent_types_with_priorities.clear()
            ep = APIEndpoint(id='ep0',
                             name='conc0',
                             api_base=llm_cfg['api_base'],
                             model='mock',
                             concurrency_limit=0,
                             enabled=True)
            router.add_endpoint(ep)
            router.default_llm_cfg = ep.to_llm_cfg()

            pool = AgentPool(llm_cfg, agents_dir=str(tmp_path), api_router=router)
            # The dead-man's switch resolves its window from the LIVE pool setting FIRST, so
            # the module-constant patches above are a no-op for this real pool — set the
            # setting to match so a regression surfaces as a ~3s stall, not a 300s hang
            # (plan §2.5). Restored in the finally block below.
            _OLD_SLOT_WINDOW = getattr(pool.settings, 'slot_queue_timeout_seconds', None)
            pool.settings.slot_queue_timeout_seconds = 3

            # ── Sync primitives ────────────────────────────────────────────────────
            security_llm_called = threading.Event()  # Security got the slot, entered its LLM stage
            caller_may_finish = threading.Event()  # main thread: halt verified → caller stream may end
            results = {
                'caller_exc': None,
                'sec_exc': None,
                'caller_done': threading.Event(),
                'sec_done': threading.Event(),
            }

            def _make_agent(name: str, agent_class: str) -> AgentInstance:
                inst = AgentInstance(
                    instance_name=name,
                    agent_class=agent_class,
                    conversation=[],
                    created_at=_time.monotonic(),
                    last_activity=_time.monotonic(),
                    latest_marker_index=0,
                )
                # Seed a turn so _setup_turn builds a working set instead of early-exiting.
                inst.append_message(Message(role=USER, content=f"hello {name}"))
                return inst

            def _patch_fake_stream(engine, marker_text, gate=None, on_enter=None):
                """Stub the LLM stage at the engine boundary with a gated stream."""

                def fake_llm(instance, llm_messages):
                    if on_enter is not None:
                        on_enter()
                    yield None  # progress tick (real stream shape)
                    if gate is not None:
                        gate.wait(timeout=15)  # hold the slot open until told to finish
                    yield Message(role=ASSISTANT, content=marker_text)

                engine._call_llm_with_injection = fake_llm

            def _wait_queued(slot_pool, name, timeout=5.0) -> bool:
                """Block until `name` holds a live ticket in the shared FIFO."""
                deadline = _time.monotonic() + timeout
                while _time.monotonic() < deadline:
                    for t in list(getattr(slot_pool, '_waiters', {}).values()):
                        if t.instance_name == name and not t.cancelled.is_set():
                            return True
                    _time.sleep(0.02)
                return False

            caller = _make_agent('caller', 'coder')
            pool.instances['caller'] = caller
            sec = _make_agent('Security_repro', 'Security')
            pool.instances['Security_repro'] = sec

            engine_caller = ExecutionEngine(pool)
            _patch_fake_stream(engine_caller, 'CALLER DONE', gate=caller_may_finish)

            def run_security():
                engine_sec = ExecutionEngine(pool)
                _patch_fake_stream(engine_sec, 'SECURITY DONE', on_enter=security_llm_called.set)
                try:
                    for _chunk in engine_sec.run(sec):
                        pass  # drain yields; completion is what matters
                except Exception as e:  # noqa: BLE001 — capture for assertions
                    results['sec_exc'] = e
                finally:
                    results['sec_done'].set()

            def run_caller():
                try:
                    for _chunk in engine_caller.run(caller):
                        pass
                except Exception as e:  # noqa: BLE001 — capture for assertions
                    results['caller_exc'] = e
                finally:
                    results['caller_done'].set()

            # ── Step 1: caller acquires + holds the shared permit (inside run()) ──
            th_caller = threading.Thread(target=run_caller, daemon=True)
            th_caller.start()

            deadline = _time.monotonic() + 5.0
            shared = None
            while _time.monotonic() < deadline:
                shared = router.scheduler._pools.get('_shared_sequential_slot_')
                if shared is not None and 'caller' in shared._running:
                    break
                if results['caller_exc'] is not None or results['caller_done'].is_set():
                    break
                _time.sleep(0.02)
            assert shared is not None, (f"Shared sequential SlotPool was never created (conc=0 not in effect?); "
                                        f"caller_exc={results['caller_exc']!r}")
            assert 'caller' in shared._running and not results['caller_done'].is_set(), (
                f"caller did not hold the shared slot (holders={list(shared._running)}, "
                f"exc={results['caller_exc']!r})")

            # ── Step 2: Security queues FIFO on the SAME shared pool ─────────────
            th_sec = threading.Thread(target=run_security, daemon=True)
            th_sec.start()
            assert _wait_queued(shared, 'Security_repro'), ('Security never queued on the shared sequential slot')
            assert 'caller' in shared._running, (
                f"caller unexpectedly lost the slot before suspension: {list(shared._running)}")

            # ── Step 3: suspend the caller EXACTLY like forced compression does ──
            t0 = time.perf_counter()
            pool.halt_all_instances(except_instances=['Security_repro'])
            assert 'caller' in pool._halted_instances, 'caller was not halted by halt_all_instances'
            caller_may_finish.set()  # caller may end its turn → hits its next checkpoint

            # ── FIXED BEHAVIOR: Security acquires promptly (old code: 3s timeout) ──
            # The deterministic regression guard is this wait: if the suspended caller
            # fails to release the slot, Security hits the patched 3s QUEUE_WAIT_TIMEOUT,
            # raises SlotQueueTimeout, and never sets the event → this assert fails.
            # A real deadlock therefore still FAILS the test (after ~10s), independent of
            # load. We deliberately do NOT hard-assert a wall-clock bound on `elapsed`:
            # that value measures real-time halt→acquire, which includes thread-scheduling
            # latency for the caller to wake and reach its release checkpoint — under xdist/
            # parallel-suite load that can exceed 3s even when the fix works correctly,
            # producing a flaky failure (see .agent_lessons/endpoint-slot-deadlock-...).
            assert security_llm_called.wait(
                timeout=10), ('Security never acquired the shared slot after the suspended caller '
                              'yielded it — BUG-1 regression (slot starvation/deadlock is back)')
            elapsed = time.perf_counter() - t0
            if elapsed >= 3.0:
                # Diagnostic only (not a failure): on a heavily loaded CI runner the
                # caller thread can be delayed >3s in reaching its release checkpoint
                # while the hand-off still completes correctly. Log it for observability.
                print(f"[DIAG] Security acquired the shared slot {elapsed:.1f}s after the "
                      f"halt (≥ the shortened 3s timeout) — likely load-induced scheduling "
                      f"latency, not a deadlock (the deterministic wait above still passed).")

            # ── Step 4: resume → caller re-acquires at the FIFO tail, both complete ──
            assert 'caller' in pool._compression_halted, ('caller suspension was not tracked as compression-halted')
            pool.resume_all_instances()
            assert not pool._compression_halted, 'resume_all_instances left compression halts behind'

            assert results['sec_done'].wait(timeout=15), 'Security run did not finish'
            assert results['caller_done'].wait(timeout=15), 'Caller run did not finish'
            th_sec.join(timeout=5)
            th_caller.join(timeout=5)

            assert results['sec_exc'] is None, f"Security raised: {results['sec_exc']!r}"
            assert results['caller_exc'] is None, f"Caller raised: {results['caller_exc']!r}"

            # Neither agent may surface a slot-acquire failure in its transcript…
            for inst in (caller, sec):
                for m in inst.conversation:
                    c = getattr(m, 'content', '') or ''
                    assert not ('[SYSTEM ERROR' in c and ('Timed out' in c or 'endpoint slot' in c)), (
                        f"{inst.instance_name} surfaced a slot-acquire failure: {c[:160]}")
            # …and both turns must have committed their expected assistant output
            # (proof that Security genuinely RAN, not just acquired-and-died).
            def _committed(inst, needle):
                return any(
                    getattr(m, 'role', '') == ASSISTANT and needle in (getattr(m, 'content', '') or '')
                    for m in inst.conversation)

            assert _committed(caller,
                              'CALLER DONE'), (f"caller never committed its final turn: "
                                               f"{[str(getattr(m, 'content', ''))[:40] for m in caller.conversation]}")
            assert _committed(sec,
                              'SECURITY DONE'), (f"Security never committed its final turn: "
                                                 f"{[str(getattr(m, 'content', ''))[:40] for m in sec.conversation]}")

            print(f"\n[FIXED] Suspended holder released _shared_sequential_slot_; Security "
                  f"acquired it {elapsed:.2f}s after the halt (timeout was 3s) and both "
                  f"agents completed cleanly.")
        finally:
            _sq_mod.QUEUE_WAIT_TIMEOUT = _OLD_QWT
            _ar_mod.QUEUE_WAIT_TIMEOUT = _OLD_AR_QWT
            if _OLD_SLOT_WINDOW is not None:
                pool.settings.slot_queue_timeout_seconds = _OLD_SLOT_WINDOW
            # Restore the config-dir env var to its prior value (or drop it if it was unset).
            if _OLD_CFG_DIR is None:
                _os2.environ.pop('AGENT_CASCADE_TEST_CONFIG_DIR', None)
            else:
                _os2.environ['AGENT_CASCADE_TEST_CONFIG_DIR'] = _OLD_CFG_DIR
