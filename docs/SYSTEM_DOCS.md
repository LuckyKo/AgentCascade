# Agent Cascade — System Documentation

**Version:** 0.66.0 (keep in sync with `agent_cascade.__version__`)
**Last Updated:** 2026-12-18
**Architecture:** Unified Single-Instance Model

---

## Table of Contents

1. [Overview](#1-overview)
2. [Architecture Principles](#2-architecture-principles)
3. [Core Components](#3-core-components)
4. [Data Flow](#4-data-flow)
    - [4.4.1 Fleet Snapshot & Stack Swap](#441-fleet-snapshot--stack-swap)
    - [4.4.2 Sessions UI & Autosave](#442-sessions-ui--autosave)
5. [Key Mechanisms](#5-key-mechanisms)
    - [5.2b Self-Compression UI Projection](#52b-self-compression-ui-projection)
    - [5.11 Grep Search & Scope Filtering](#511-grep-search--scope-filtering)
6. [Parallel Instance Separation](#6-parallel-instance-separation)
7. [Agent Templates & DNA](#7-agent-templates--dna)
    - [Canonical System Prompt Assembly](#canonical-system-prompt-assembly)
8. [WebUI Architecture](#8-webui-architecture)
9. [Memory-Hint System](#9-memory-hint-system)
10. [Skill System](#10-skill-system)
11. [Tool System & MCP Discovery](#11-tool-system--mcp-discovery)
12. [External CLI Agents (`call_cli_agent`)](#12-external-cli-agents-call_cli_agent)
13. [Crash Forensics Capture](#13-crash-forensics-capture)
14. [Log & Knowledge Index (FTS5)](#14-log--knowledge-index-fts5)

---

## 1. Overview

### What Is Agent Cascade?

Agent Cascade is a modular multi-agent system designed to delegate complex tasks across specialized AI agents that collaborate in real time. Rather than relying on a single monolithic model to handle every request, Agent Cascade breaks work into manageable pieces and assigns each piece to the most appropriate agent — coder for code generation, researcher for information gathering, orchestrator for coordination — while maintaining full visibility through a live WebSocket connection to the UI.

### The Problem It Solves

Previous versions of multi-agent systems suffered from **structural duality**: the "main" agent (orchestrator) and sub-agents were implemented through entirely separate code paths. Every feature — state management, loop detection, compression, logging, parallel execution — had to be coded twice with subtle differences between the two paths. This led to bugs where fixes applied to one path but not the other, creating inconsistent behavior and making maintenance error-prone.

Agent Cascade eliminates this duality entirely. Every agent — including the orchestrator — is treated as an equal instance within a shared pool, executing through the same loop, reading from the same data structures. There is no special-case handling for any agent type.

### Key Capabilities

| Capability | Description |
|------------|-------------|
| **Multi-Agent Delegation** | Agents call other agents via `call_agent`, which creates new instances in the pool — either synchronously (blocking) or in parallel (non-blocking, with notification on completion) |
| **Memory Persistence** | All agent conversations are written to append-only JSONL log files. Sessions can be restored from disk after a crash or restart using a marker stacking reload algorithm |
| **Context Compression** | When an agent's conversation approaches token limits, the system automatically compresses older messages into summary markers, keeping the working set within budget while preserving context through cumulative summaries |
| **Loop Detection & Recovery** | The system detects when agents enter repetitive behavior patterns and automatically rolls back to a prior state with a corrective hint, retrying up to `max_auto_rollbacks` (default 5) before escalating |
| **Parallel Execution** | Multiple sub-agents can run concurrently in a thread pool, each with its own execution loop, while the caller waits for notifications via message queues |
| **Halt/Resume/Terminate** | Any agent instance can be paused or resumed at any time from the UI. Agents also auto-dismiss after a configurable idle period to keep the pool clean |
| **Security Review** | Sensitive tool calls (shell commands, file writes) trigger a Security Advisor agent that analyzes the request and approves or rejects it before execution proceeds |
| **Skill System** | Reusable cross-project procedures (`SKILL.md`) are discovered, auto-loaded into context, evolved via `propose_skill`, and **automatically invalidated/rebalanced** — low-quality or stale skills are auto-retired, so an agent never accumulates dead expertise. See §10 |
| **Media Generation** | A `media_gen` tool drives image / video / audio generation through pluggable backends (Stable Diffusion, ComfyUI, TTS), configured via the `/api/media_gen*` and `/api/image_gen*` REST surface and a WebUI settings tab. See §3.4 |
| **Secure Remote Control** | The REST/WebSocket surface is loopback-only by default and gated by an API-key auth gate (`agent_cascade/auth.py`) when exposed; a non-loopback bind without a key refuses to boot (fail-closed). See §3.4 |

---

## 2. Architecture Principles

### The Unified Single-Instance Model

At the heart of Agent Cascade is a simple but powerful principle:

> **Every agent instance — including the "main" orchestrator — is an instance of the same class, managed by the same pool, using the same data structures, executing through the same loop.**

The orchestrator is not a special super-agent. It is simply the first agent created in the pool, with its `instance_name` serving as the session identifier (e.g., "Maine"). When it calls `call_agent`, it invokes other instances of the exact same execution engine — nothing more, nothing less.

### Before vs. After: Eliminating Duality

```
OLD ARCHITECTURE (Dual Paths)          NEW ARCHITECTURE (Unified)
┌──────────────────────────┐           ┌──────────────────────────┐
│ "Main Agent" Path        │           │  Single Execution Loop   │
│ - session['history']     │           │                          │
│ - run_agent_thread()     │    →      │  ExecutionEngine.run()   │
│ - build_state()          │           │  (one path for all)      │
├──────────────────────────┤           ├──────────────────────────┤
│ "Sub-Agent" Path         │           │  AgentPool               │
│ - instance_conversations │           │  - instances dict        │
│ - _stream_sub_agent_call │           │  - single state source   │
│ - get_sub_agent_state()  │           │                          │
└──────────────────────────┘           └──────────────────────────┘
  Feature implemented twice              Feature implemented once
```

### Core Design Decisions

1. **No inheritance hierarchy for agent types.** The OrchestratorAgent extends the same base class (Assistant) as every other agent. There is no "parent" class with extra methods that sub-agents lack.

2. **One loop, one path.** A stateless `ExecutionEngine.run()` method handles all execution — LLM calls, tool execution, compression checks, async message injection, and loop detection — decomposed into focused phases.

3. **Single source of truth for state.** All conversation history lives in `pool.instances[name].conversation`. The API server never holds its own copy of any agent's messages; it always reads from the pool.

4. **`call_agent` is a regular tool.** There is no special interception in the orchestrator. When an agent calls `call_agent`, it goes through the standard tool execution path, which delegates to another agent instance via the pool.

5. **The API server is a state broadcaster, not an execution engine.** It reads state from the pool and broadcasts updates to connected WebSocket clients. All execution happens within the pool's thread pool or the ExecutionEngine.

---

## 3. Core Components

### 3.1 AgentInstance

**What it represents:** A single agent — any agent, regardless of type or role. This is the fundamental unit of computation in the system.

**Key fields:**

| Field | Type | Purpose |
|-------|------|---------|
| `instance_name` | `str` | Unique identifier (e.g., "Maine", "Coder1", "Researcher3") |
| `agent_class` | `str` | Template class name defining capabilities (e.g., "Orchestrator", "coder", "researcher") |
| `conversation` | `List[Message]` | Full cumulative message history for this instance — the single source of truth |
| `state` | `AgentState` | Current lifecycle state: IDLE, RUNNING, SLEEPING, COMPLETING, or TERMINATED |
| `max_turns` | `Optional[int]` | Per-agent turn limit (None = use default of 50) |
| `parent_instance` | `Optional[str]` | The instance that created this one (None for the root/main agent) |
| `created_at` | `float` | Monotonic timestamp when the instance was created |
| `last_activity` | `float` | Monotonic timestamp of the most recent message or action |
| `compression_summary` | `Optional[str]` | Current cumulative summary if compression has occurred |
| `latest_marker_index` | `int` | Index in conversation where the latest compression marker was inserted |

Halt state is **not** stored on the instance itself. It lives in the pool's `_halted_instances` set, ensuring a single source of truth for halt status across all threads.

### 3.2 AgentPool

**What it represents:** The central coordinator that manages all agent instances, their lifecycle, and cross-cutting concerns. It is intentionally lightweight — delegating specialized responsibilities to focused manager modules rather than owning everything directly.

**Responsibilities:**

- **Instance Registry:** Maintains `instances: Dict[str, AgentInstance]` — the authoritative source for all agent state
- **Template Registry:** Holds pre-loaded agent templates (`templates: Dict[str, Assistant]`) that define each agent class's capabilities, system prompts, and tool mappings
- **Message Routing:** Per-agent message queues (`message_queues: Dict[str, List[str]]`) handle async communication between agents
- **Halt State:** Simple set-based tracking (`_halted_instances: set`) for pause/resume functionality
- **Delegation:** Routes specialized concerns to focused manager modules

**Manager Delegation:**

| Manager | Responsibility | Why Delegated |
|---------|---------------|---------------|
| `ParallelAgentManager` | Parallel execution, active stack tracking, task lifecycle management | Complex thread pool coordination with RLock-based state management |
| `LoggerManager` | Logger creation, session recovery from JSONL logs, compression sync | Distinct lifecycle involving file I/O and disk persistence |
| `IdleManager` | Idle detection, auto-dismissal of abandoned agents, background cleanup thread | Background daemon thread with configurable timeout logic |

Halt state and message routing remain as simple attributes on the pool because they are straightforward data structures with minimal logic — wrapping them in a separate manager would add indirection without benefit.

```
┌─────────────────────────────────────────────────┐
│                  AgentPool                       │
│                                                  │
│  owned directly:                                 │
│    instances: Dict[str, AgentInstance]           │
│    templates: Dict[str, Assistant]               │
│    settings: PoolSettings                        │
│    _halted_instances: set                        │
│    message_queues: Dict[str, List[str]]          │
│                                                  │
│  delegated to managers:                          │
│    └─ ParallelAgentManager (thread pool)         │
│    └─ LoggerManager (file I/O)                   │
│    └─ IdleManager (background thread)            │
└─────────────────────────────────────────────────┘
```

### 3.3 ExecutionEngine

**What it represents:** The single, unified execution loop that drives every agent turn. It is stateless — receiving an `AgentInstance` as a parameter and yielding state updates to the caller.

**Phase-Based Design:**

The ExecutionEngine decomposes each agent turn into five focused phases:

```
ExecutionEngine.run() — Phase Flow
═══════════════════════════════════

┌─────────────────────┐
│ Phase 1: Setup      │ ← Prepare system message, check for manual commands
│ _setup_turn()       │   Build LLM-visible message set from conversation
└────────┬────────────┘
         │
         ▼
┌─────────────────────┐
│ Phase 2: Pre-LLM    │ ← Stop/halt checks, async message injection,
│ Checks              │   compression check/force, loop detection
│ _pre_llm_checks()   │
└────────┬────────────┘
         │
         ▼
┌─────────────────────┐
│ Phase 3: LLM Call   │ ← Invoke LLM with active function injection
│ With Injection      │   Stream response back to caller
│ _call_llm_with_     │
│ injection()         │
└────────┬────────────┘
         │
         ▼
┌─────────────────────┐
│ Phase 4: Response   │ ← Normalize response, handle auto-continue on
│ Processing & Tool   │   truncation, detect and execute tool calls
│ Execution           │
│ _process_response() │
└────────┬────────────┘
         │
         ▼
┌─────────────────────┐
│ Phase 5: Post-Turn  │ ← Check for final answer, wait for parallel
│ Checks              │   agents to complete, drain post-generation queue
│ _post_turn_checks() │
└────────┬────────────┘
         │
         ▼
   (loop back to Phase 2 or exit)
```

Each phase is a focused method (~20-60 lines), making them independently testable and easy to reason about. The ExecutionEngine itself does not maintain internal state between calls — all context flows through the `AgentInstance` parameter.

**Run-end queue contract (BUG_0434):** a user message can arrive after the last turn's
`_post_turn_checks` drain but before `run_agent_thread` clears `session['generating']`.
`_run_finalize` therefore drains `message_queues` only for a **terminal** run (Stop /
dismissal / superseded); on a normal completion the message stays queued. The API run-end
hook (`api_server._retrigger_stranded_message`) then starts a follow-up run for an IDLE
instance with a queued message, so the message is answered instead of silently dropped, and
`has_messages` cannot block the AFK idle nudge (§5.10) forever. SLEEPING instances are owned by the
sleep/wake path; a requested Stop / session switch suppresses the follow-up.

### 3.4 API Server

**What it represents:** The WebSocket state broadcaster **and** the configuration / control REST surface. It does not execute agents or own conversation state. It receives WebSocket connections, broadcasts pool state updates, relays user messages into the pool's queue system, and exposes an HTTP API for reading and mutating server-side configuration and control state.

**Key responsibilities:**

- **WebSocket Broadcasting:** Periodically snapshots the pool state and sends it to all connected clients via WebSocket
- **Message Ingestion:** Receives user input through the API router and enqueues it into the appropriate agent's message queue
- **State Serialization:** Converts `AgentInstance` data into JSON-serializable formats for UI rendering, always reading from `pool.instances`
- **Security Review Orchestration:** When a tool call requires approval, triggers the Security Advisor agent and waits for its verdict
- **Configuration / Control REST Surface:** Serves HTTP endpoints that read and mutate server-side configuration and control state (the UI's settings panels call these). Endpoint families, by name:
  - **Endpoint config:** `/api/endpoints` (GET / PUT / DELETE, bulk update, priorities)
  - **MCP server config:** `/api/mcp-config` (GET / PUT), `/api/mcp-status` (GET), `/api/mcp-toggle` (POST) — see the MCP subsection below
  - **Media-gen config:** `/api/image_gen*`, `/api/media_gen*`
  - **Skills:** `/api/skills*` (including threshold, toggle, migrate)
  - **Sessions:** `/api/sessions`, `/api/session/restore`, `/api/state/save`, `/api/state/load`
  - **Control:** `/api/restart`, `/api/approve`, `/api/reject`, `/api/afk`, `/api/auto_security`
  - **Diagnostics / utility:** `/api/telemetry*`, `/api/find_file`, `/api/parse`

  These endpoints read and write config files and pool flags; they do not run agent loops.

**What it does NOT do:**

- ❌ Does not hold any copy of agent conversation history
- ❌ Does not execute agents directly
- ❌ Does not manage agent lifecycle (creation, dismissal, resurrection)
- ❌ Does not perform compression or loop detection

#### MCP Server Configuration

The API Server also owns the MCP (Model Context Protocol) server configuration — the set of external tool servers the system can connect to. This is a self-contained config/control feature:

**Source of truth:** `config/mcp_servers.json` — a raw servers-map keyed by server name. Each entry holds `command`, `args`, optional `env`, and an `enabled` boolean. A server's `enabled` flag **defaults to true when the key is absent** (the status handler treats a missing flag as enabled); the shipped file sets both of its entries to `false`, so they are present but disabled until toggled on. Servers are initialized at startup from this file — it is not derived from `PoolSettings`.

**REST surface** (in `agent_cascade/api_server.py`; cite by route name, as this file's line numbers shift between edits):

| Route | Method | Behavior |
|-------|--------|----------|
| `/api/mcp-config` | GET | Return the raw `config/mcp_servers.json` contents (`{}` if the file is absent) |
| `/api/mcp-config` | PUT | Validate and write the servers-map back to `config/mcp_servers.json` |
| `/api/mcp-status` | GET | Per-server `[{name, enabled, connected, tool_count}]` — config from the file, live connection state read from the `MCPManager` singleton |
| `/api/mcp-toggle` | POST | Toggle one server on/off: connect/disconnect it live, then persist the `enabled` flag to the file |

`config/mcp_servers.json` is the single source of truth for the `enabled` flag; live connection state is read separately from `MCPManager` under its lock.

**WebUI:** an on-demand settings tab, `sub-mcp-config`, that edits `config/mcp_servers.json`. It is **not** part of the normal sub-agent tab set — it is opened only when the user clicks the "Open MCP Config" button, and is deliberately excluded from sub-agent tab cleanup so it is never auto-closed.

#### Network Security & Auth Gate

The API server binds to **loopback (`127.0.0.1`) by default**, and its REST/WebSocket surface is
protected by a global auth-gate middleware (`agent_cascade/auth.py`) with an append-only audit
log (`agent_cascade/audit.py`). The gate is **inert by default**: a loopback bind with no key
configured behaves exactly as before (local WebUI / Telegram control, no client change). When the
server is exposed beyond loopback — a mesh/proxy bind via `AGENT_CASCADE_HOST` **or** a key is set —
the gate is **enforced**: mutating routes require an admin key (`AGENT_CASCADE_ADMIN_API_KEY`),
read-only dashboards can use a viewer key (`AGENT_CASCADE_VIEWER_API_KEYS`), and a non-loopback
bind with **no** key **refuses to boot** (fail-closed). Credentials travel via the `X-API-Key`
header (or `Authorization: Bearer` / `?api_key=`). This makes remote control *authenticated +
audited*, not safe-by-default; the design is transport-agnostic (WireGuard / Tailscale / reverse
proxy / SSH tunnel — only the runbook differs). See `docs/secure-remote-control.md`.

### 3.5 API Router

**What it represents:** A multi-endpoint failover and concurrency management layer that sits between the API server and the LLM provider (e.g., OpenAI, Anthropic). It ensures reliable LLM access through endpoint redundancy.

**Key features:**

- **Multi-Endpoint Support:** Routes requests across multiple API keys/endpoints for reliability
- **Concurrency Management:** Limits how many agents can simultaneously call a given agent class's endpoint, preventing rate limit violations
- **Failover Logic:** Automatically retries failed requests on alternative endpoints
- **Per-Class Quotas:** Different agent classes may have different concurrency limits based on their LLM cost and rate limits
- **Fleet Rate Limiter (opt-in, `AGENT_CASCADE_FLEET_RATE_LIMIT_ENABLED=1`):** Coordinates parallel agents sharing a normalized `api_base` (`api_router_pkg/fleet_limiter.py`) at `call_with_fallback`'s pre-fire gate via a reservation-based RPM token bucket (eliminating sliding-window expiry stampedes), an optional aggregate TPM pre-throttle (`rate_limit_tpm`, with pre-flight payload token estimation and post-call usage reconciliation), and a shared reactive HTTP 429 cooldown honouring `Retry-After` with staggered wakeups. Single-agent endpoints (`concurrency_limit` 0 or 1) bypass cooperative cooldown/stagger as a no-op; default OFF preserves the legacy per-endpoint sliding window and per-agent backoff.

**Persistence and instance separation:** endpoints, `agent_priorities`, and the General Settings
`default_llm_cfg` persist in the project `config/` dir under an instance-scoped name (same rule
as `pool_settings`): `api_endpoints.json` in single-instance mode, `api_endpoints_<id>.json` when
`AGENT_CASCADE_INSTANCE_ID` is set. A named instance that only has the legacy unsuffixed file gets
a one-time copy on load. Pytest processes set a `test_<pid>` instance ID, and
`_load()`/`_save()`/`ensure_api_endpoints_config()` refuse the live single-instance file outright,
so a test can neither read the real endpoint list (real LLM traffic) nor overwrite it. See
BUG_0296.

### 3.6 Compression System

**What it represents:** The mechanism that keeps agent conversations within token budget by summarizing older messages while preserving critical context through cumulative markers.

**Two trigger paths:**

| Path | Trigger | Process |
|------|---------|---------|
| **System-Triggered (Forced)** | Token usage exceeds the force threshold (`compression_force_threshold`, default 96%) | Runs inline within the agent's execution thread via `_pre_llm_checks()`. Optimized for speed — no agent overhead. |
| **Tool-Triggered (Explicit)** | Agent calls `compress_context` tool | Delegates to a dedicated Compression Agent for quality control. Better prompts and reasoning about what to preserve. |

Both paths ultimately call the same underlying compression logic in `agent_cascade/compression/core.py`, but they differ in their approach: system-triggered is fast and automatic, while tool-triggered produces higher-quality summaries through deliberate agent reasoning.

**Overfeeding Safeguard:** Before sending messages to the compressor, the system performs actual token counting (not rough estimates) to verify that target messages fit within 90% of the compressor's context window. If they don't — TRUE overfeeding is detected and the agent is terminated with a clear diagnostic showing exact token counts. A safety net counter (default 100 compressions, configurable via `AGENT_CASCADE_DEFAULT_COMPRESSION_MAX_ATTEMPTS`) guards against infinite loops if token counting fails silently.

**Warm Instance Reuse (BUG_0330, default OFF):** When `AGENT_CASCADE_COMPRESSOR_REUSE=1`, L1 compression, L2 consolidation, and compaction review reuse fixed-name *warm* instances (`Compressor_warm`, `CompressorReviewer_warm`) instead of spawning a fresh instance per op, so the stable `conversation[0]` system prefix hits the server-side KV cache. Exactly one op may own a warm instance at a time, enforced by a process-level claim registry (`agent_cascade/compressor_reuse.py`) — the second concurrent op falls back to a fresh spawn (FIFO fairness is untouched: claims live at the instance layer, slots at the scheduler layer). The claim covers the whole run and is released in the caller's `finally` after cleanup; warm instances are exempt from idle reaping. Consolidation additionally supports **no-drop re-interrogation**: on a `[LOSS]` reviewer verdict inside the validation gate, the *same* warm Compressor (whose context still carries the rejected summary) is re-interrogated with the flagged items via an append-only continuation turn — no conversation reset — degrading to the classic fresh-respawn path whenever the warm session is unavailable. `AGENT_CASCADE_COMPRESSOR_REUSE_MAX_REUSES` (default `0` = disabled) bounds warm-instance lifetime: after N reuses the warm slot is dropped so the next op re-seeds fresh.

---

## 4. Data Flow

### 4.1 End-to-End Request Flow

Here is how a user message flows through the entire system:

```
┌─────────────────────────────────────────────────────────────────────┐
│                        END-TO-END DATA FLOW                         │
│                                                                     │
│  [User Types Message]                                               │
│       │                                                             │
│       ▼                                                             │
│  ┌──────────┐                                                      │
│  │  WebUI   │ Sends message via WebSocket                          │
│  └────┬─────┘                                                      │
│       │                                                             │
│       ▼                                                             │
│  ┌──────────┐                                                      │
│  │ API      │ Receives on WebSocket endpoint                       │
│  │ Server   │ Enqueues into pool.message_queues                    │
│  └────┬─────┘                                                      │
│       │                                                             │
│       ▼                                                             │
│  ┌──────────────────┐                                              │
│  │ ExecutionEngine  │ Picks up queued messages                     │
│  │ run() loop       │ Phase 2: drains queue, runs pre-LLM checks   │
│  └────┬─────────────┘                                              │
│       │                                                             │
│       ▼                                                             │
│  ┌──────────────────┐                                              │
│  │ LLM Provider     │ Receives messages via API Router             │
│  │ (OpenAI, etc.)   │ Returns streamed response                    │
│  └────┬─────────────┘                                              │
│       │                                                             │
│       ▼                                                             │
│  ┌──────────────────┐                                              │
│  │ ExecutionEngine  │ Phase 4: normalizes response                 │
│  │ _process_        │ Detects tool calls, executes tools           │
│  │ response()       │ Logs all messages                            │
│  └────┬─────────────┘                                              │
│       │                                                             │
│       ▼ (loop back to Phase 2 if more turns needed)                 │
│                                                                     │
│  ┌──────────────────┐                                              │
│  │ API Server       │ Broadcasts state updates                     │
│  │ broadcast_state()│ → WebSocket → WebUI                          │
│  └──────────────────┘                                              │
│                                                                     │
│  [User Sees Response in UI]                                         │
└─────────────────────────────────────────────────────────────────────┘
```

### 4.2 Inter-Agent Communication Flow

When an agent calls another agent via `call_agent`:

```
Agent A (caller)                    AgentPool                      Agent B (callee)
═══════════════════════              ══════════                     ══════════════

1. Detect tool call: call_agent    2. Check concurrency limits     6. Create AgentInstance
   (instance_name, agent_class)      via _acquire_slot()                in pool.instances
                                      │                               7. Build system + task
                                      ▼                               messages for Agent B
                          All calls async now                        8. ExecutionEngine.run()
                              │                                     loop: Phases 1-5
                              ▼                                            │
                      ThreadPoolExecutor                                  │
                      .submit(task_wrapper)                               │
                                      │                                    9. On completion:
                                      │                                        pool.send_message() →
                                      │                                    Agent A's queue
                                      │                                         │
                                      │                                    10. Agent A drains
                                      │                                        queue on next iteration
```

### 4.3 State Broadcasting Flow

The API server broadcasts state updates to all connected WebUI clients:

```
Pool State Changes (any agent turn, compression, new instance)
       │
       ▼
┌───────────────────┐
│ build_state()     │ ← Snapshot pool.instances (thread-safe copy)
│ or                │
│ build_stream_     │ ← Lightweight delta for streaming updates
│ update()          │
└───────┬───────────┘
        │
        ▼
┌───────────────────┐
│ serialize_message │ → Convert Message objects to JSON-serializable dicts
│ ()                │   Take only last 100 messages per instance (performance)
└───────┬───────────┘
        │
        ▼
┌───────────────────┐
│ WebSocket         │ → Send JSON snapshot to all connected clients
│ broadcast()       │
└───────┬───────────┘
        │
        ▼
┌───────────────────┐
│ WebUI             │ ← Receives update, renders tabs/messages
│ (React/Vanilla JS)│   Builds agent tree from flat instances dict
└───────────────────┘
```

#### 4.3.1 Settings Snapshot (backend-authoritative)

Every user setting is described once in `agent_cascade/settings_registry.py` (`SettingSpec`:
kind, type, default, persist bucket, handler, broadcast flag, sensitivity). The same table
drives validation of incoming deltas, the `pool_settings` snapshot emitted in `state` /
`stream_update` frames, and `GET /api/settings`.

- **Buckets.** `pool`/`extra` keys persist to `config/pool_settings.json`; `llm` keys
  (`LLM_CFG_KEYS`) persist to `config/api_endpoints.json::default_llm_cfg`; `session` keys
  persist to `config/session_state.json`.
- **Broadcast.** `build_pool_settings_snapshot()` emits every `broadcast=True` registry key,
  plus the LLM bucket: `_add_pool_runtime_settings()` emits `api_base`/`model` (falling back
  to `''`) and every other non-sensitive `LLM_CFG_KEYS` entry present in `default_llm_cfg`.
  `api_key` is `sensitive` and never leaves the server. The key set is derived from the
  registry, so a new LLM key cannot silently fall out of the snapshot.
- **Hydration.** The WebUI's `POOL_SETTINGS_MAP` maps each server key to its DOM control;
  `syncPoolSettings()` applies the snapshot on every frame (skipping only the focused
  control). A key missing from the map stays on its HTML default, which the next save would
  then re-send over the persisted value — add the map entry in the same change as the key.
- **Writes.** The UI sends only changed keys as `update_settings {base_revision, changes}`
  deltas, never a full `update_config` push. `queueSettingChange()` drops changes before the
  first authoritative snapshot has arrived and no-ops values that already match it, so the
  UI cannot stomp persisted settings with un-hydrated defaults.
- **Stack-swap toggles (`BUG_0345`).** `enable_stack_swap` and `stack_restore_on_boot` are two
  `extra`-kind registry keys (`_EXTRA_KEYS` → top-level `pool_settings.json`, `save_trigger=True`,
  in `BROADCAST_KEYS`); `_EXTRA_PERSIST_KEY_COUNT` is 6 while `_POOL_SETTINGS_KEY_COUNT` is now 140.
  Their live values are runtime-state-sourced (`_RUNTIME_SOURCED`, read from the `settings` module,
  not `PoolSettings`), so the snapshot emits the current `settings.ENABLE_STACK_SWAP` /
  `settings.STACK_RESTORE_ON_BOOT`. `_handle_enable_stack_swap` ignores updates while
  `AGENT_CASCADE_ENABLE_STACK_SWAP` is set (`ENABLE_STACK_SWAP_FROM_ENV`), so an explicit env var
  always wins over the UI toggle. Note the seed default (`_SEED_DEFAULTS: enable_stack_swap=False`,
  `stack_restore_on_boot=True`) is only the table fallback; the runtime module default for
  `ENABLE_STACK_SWAP` is ON (see §4.4.1).

### 4.4 Session Persistence Flow

```
During Normal Operation:
  ┌──────────────┐     Append-only     ┌──────────────────┐
  │ AgentInstance │ ──────────────────→ │ JSONL Log File   │
  │ (in memory)   │                     │ (on disk, audit) │
  └──────────────┘                      └──────────────────┘

During Compression:
  Marker inserted at cut position in BOTH:
    - JSONL file (at appropriate position, O(n) insert)
    - In-memory conversation (after trimming discarded messages)

During Session Recovery (crash/restart):
  ┌──────────────────┐     Forward pass      ┌──────────────┐
  │ JSONL Log File   │ ─────────────────────→│ AgentInstance│
  │ (on disk)        │   Find markers, take  │ (in memory)  │
  │                  │   tail after last     │              │
  └──────────────────┘                       └──────────────┘

Resurrection via log_file parameter:
  Orchestrator calls call_agent(..., log_file="/path/to/AgentX.jsonl")
    → LoggerManager.load_session_from_log() reconstructs conversation
    → AgentInstance recreated in pool with restored history
```

**New Session — park + named root (`BUG_0345`).** In the WebUI, **New Session** (WS `stacks_new`,
`ws_handlers.py::handle_stacks_new`) opens a name dialog, **parks** the current fleet as a recoverable
snapshot (trigger `new_session`) and creates a clean-named root — it never wipes the old work.
An empty name yields `Maine` (via `DEFAULT_SESSION_NAME`); a typed name yields
`<name>` (or `<name>_2`, `<name>_3`, … if the name is already live in the pool). If root creation fails the parked envelope is re-activated (the pool is never left
empty). Boot restore re-points the same way: after activating a saved stack, `session['session_name']`
is re-pointed to the restored root (not the previous name), so a follow-up message routes to it without
spawning a duplicate root.

**Import modes (legacy log/JSON loading).** A separate **Import** window lists on-disk JSONL logs and
loads one via `POST /api/session/restore` (`api_server.py:2245-2327`) with `mode ∈ {replace, add,
new_stack}` (default `replace`):
- `replace` — clears sub-agents, loads the log as the active session, re-points `session_name`, registers the active stack.
- `add` — loads the log as an **additional** root (`clear_sub_agents_before_load=False`), keeping the current fleet; `session_name` is left unchanged.
- `new_stack` — parks the active stack first (trigger `import`), then loads the imported log as the new active stack. Coerced to `replace` when `ENABLE_STACK_SWAP` is off.

The import window also accepts a **full path typed by the user** (`#importPathInput`, BUG_0477), not
just the server's `/api/sessions` listing — the `load_session` handler takes any path the server process
can read (local-trust model, no allowed-roots restriction). A missing or non-log file is rejected with
an actionable error (`Log file not found: <path>` / `Not a valid AC session log (no messages found)`)
**before** the active stack is parked, so a typo cannot record a spurious snapshot of the live session.

### 4.4.1 Fleet Snapshot & Stack Swap

Everything below is gated on `settings.ENABLE_STACK_SWAP`. Precedence of that gate (top wins):
an explicit `AGENT_CASCADE_ENABLE_STACK_SWAP` env var (authoritative — UI/WS/REST updates are
ignored while it is set), else the persisted `pool_settings.json::enable_stack_swap` applied at boot,
else the settings-module import default, which is **ON**. The feature's full state — every running
instance's conversation log, clocks and (optionally) backend KV cache — can be frozen into an on-disk
**fleet snapshot** and later swapped back in, letting an operator park the whole live fleet (stack) and
atomically activate a different parked one. The **Sessions panel** (§4.4.2) is the user-facing view of
these saves; the toggles that control them are persisted `enable_stack_swap` / `stack_restore_on_boot`
(boot restore **ON** by default, independent of the autosave knob). Since BUG_0478 each stack keeps a
**single** frozen state embedded in its root session file's `stack_state` — the separate `snapshots/*.json`
envelope files, the in-memory registry, and the prune/quarantine rotation are gone.
**KV is a best-effort cache**: a snapshot may carry a KV
config block to *verify/arm* on restore, but the stack code only ever *fires save/load — it never
deletes KV files* (the JSONL log is the source of truth; orphaned KV files are acceptable).

```
Stack Swap (atomic park + activate):
  ┌─────────────────────────── active stack (ROOT) ──────────────────────────┐
  │ live instances ── park_active_stack ──► stack_state embedded in the      │
  │        (a save is a manifest: it never rotates/rewrites a log)           │
  │                                            root session file             │
  │                                            │ pointer persisted           │
  │                                            ▼                               │
  └─ pool cleared ─── activate_stack(target_env) ───► target stack rehydrated ─┘
       (M2 rollback: if target activation fails, re-activate the source from
        the in-memory envelope; the pool is never left empty. KV files: verify/arm
        on restore only — the stack code never deletes them.)
```

**Core (single source of truth — `agent_cascade/snapshot.py`):**
`park_active_stack` (capture → embed into the root session file's `stack_state`), `activate_stack`
(rehydrate), `swap_stack` (park source then activate target, with rollback), `snapshot_stack`
(non-destructive capture), `delete_stack` / `delete_snapshot` (refuse the active stack / clear the
embedded state), `retire_snapshots_for_log` (compaction-aware invalidation of a log's embedded state),
and `list_stacks` the single read model REST / WS / Telegram all render from so they can't drift.

**KV coverage (which instances get a KV block):** explicit captures (park / Save now / shutdown /
restart) stay best-effort over every instance whose endpoint is `state_save_enabled` and resolves.
The **automatic turn-end save** (`only_streaming=True`) is narrower: only instances that are
*actively streaming* right now — a live LLM stream (`utils.streaming.instance_llm_in_flight`) —
plus the finishing instance named in `retain_cell`. A resolvable endpoint alone is not enough:
every instance keeps a cached/effective endpoint, so idle siblings and callers blocked on a
`call_agent` child would also qualify, and their sessions are no longer retained by the engine —
saving them is refused (400/409) after a multi-GB attempt, and can race the live stream on a shared
concurrency-1 slot. The finishing root's stream has ended and its slot is released by the time the
snapshot runs, but its retained session is the freshest and is exactly what a later resume wants.
Saves carry only a `label` (`<instance_name>_<kv_birth_ts>`) plus the endpoint `model`; the
autoloader saves whatever is currently loaded under that label.
Instances without a KV block still get their conversation log (always captured) and restore with
`kv: null`, i.e. cold-start for the LLM but complete conversation state.

**Best-effort save (BUG_0481, gate removed):** The save returns a classified `KvSaveResult`
(`saved`/`skipped`/`failed`+kind), but AC-initiated slot swaps are NO LONGER gated on it —
the swap proceeds regardless of the save outcome, since KV state is a warm-context
optimization, not a requirement. A failed save just means the child starts cold. The
former `KV_SWAP_SAVE_GATE` setting (transient/strict/off) was removed.

**Single-state model (BUG_0478):** each stack keeps only its newest frozen state — a save **overwrites**
the root session file's `stack_state`; there is no retention rotation and no per-stack history
(`rollback_to_snapshot` accepts only the embedded state). `SNAPSHOT_HISTORY_SIZE` survives solely as an
accepted-but-unused env var (compatibility only).

**Park/restore re-drive (QPL, BUG_0483 + BUG_0494):** every parked member carries a durable
`park_state`. `REISSUE` members land **SLEEPING** on restore and are woken by the background
re-drive driver (`park_resume`), the **sole** wake source; `IDLE_PARKED` members restore quiescent
and are never driven. The authority for *whether/whom* to drive is the restored **envelope's**
`REISSUE` set, not a pre-park live gate (`pool.active_stack` tracks system agents only, so a main
agent parked mid-turn can read as "not mid-turn"). A **transient Security advisor**
(`Security_guard` / `Security_skilladvisor`, `agent_class == 'Security'` **with no
`call_agent` children** — a delegating Security instance is durable work) is never a resume
member: its per-request verdict is cancelled at the park (the blocked
`request_user_approval` observes `_pending_swap_event` and returns a cancellation), it is
dropped from the captured stack / parent edges, and it parks `IDLE_PARKED` (warm,
reuse-eligible). If the caller's tool call is still open it re-dispatches on restore through
a **fresh** approval + check. As a final safety net, `park_resume.check_post_swap_health`
settles any non-`REISSUE` instance left **SLEEPING** with no live owner to **IDLE** (drops
its frozen carrier and logs `[FLEET_HEALTH]`), so a stray transient can never wedge the
fleet. If the restore lands while the **pool is stopped**, the driver cannot kick turns, so
it arms a one-shot deferred wake on the pool (`_deferred_resume`); the `stopped` setter
drains it on the stop→run transition (headless), so a mid-turn park is not stranded across
a stop/resume cycle.


**Surfaces (all gated on `ENABLE_STACK_SWAP`; return 501/warning when off):**

| Surface | Operations |
|---------|------------|
| REST `/api/stacks` | `GET` list (returns `active_stack_id`, `stacks`, `details` incl. `enabled`); `POST /api/stacks/swap` `{target_stack_id[, target_snapshot_id]}`; `POST /api/stacks/{id}/snapshot`; `DELETE /api/stacks/{id}` (409 if active); `DELETE /api/stacks/{id}/snapshots/{snapshot_id}` (delete one save) |
| WebSocket | `stacks_list`, `stacks_swap`, `stacks_snapshot`, `stacks_new` (New Session), `stacks_delete` (save or whole stack) → responses on `stacks_result` |
| Telegram | `/snapshot [stack-id]`, `/stack list`, `/stack swap <stack-id>` |

### 4.4.2 Sessions UI & Autosave

The **Sessions panel** (`web_ui`: `#sessionsList` list + `#activeSessionCard` active card, rendered from
the `GET /api/stacks` `details`) shows a flat newest-first list of saves — one row per stack's embedded
save — with the **root agent's caption** (read by the single-source `session_caption.py`, shared by the REST and
snapshot paths so they can't drift), the save **trigger** and **time**, and the clean identity in
the meta line. Per-row **Open** (swap to that stack; parks the live one first) and **Delete**; **Save
now** on the active card (refused while generating).

**Autosave triggers** (each gated on `ENABLE_STACK_SWAP`; the automatic ones also on
`SNAPSHOT_AUTOSAVE_ENABLED`):

| Trigger | Where | Note |
|---|---|---|
| New session | `park_active_stack(trigger='new_session')` | park is inherent to New Session |
| Swap / import | `park_active_stack(trigger='swap'`/`'import')` | parking the source is inherent |
| Restart | `snapshot_stack(trigger='restart')` before `restart_server_process()` | REST `/api/restart` |
| Shutdown | `snapshot_stack(trigger='shutdown')` | `@app.on_event('shutdown')` **and** the signal handler, made idempotent by `_stack_saved_on_exit` — exactly one save |
| Root run-end | `maybe_autosave_on_task_end(pool, inst)` in `engine/run_loop.py` | fires on **root** instances only (a save is a pure manifest, so it is safe while siblings still run — no quiescence gate, no log rotation) |

`stack_restore_on_boot` (ON by default, independent of the autosave knob) restores the persisted active
stack at boot (`load_boot_stack` → `activate_stack`), re-pointing `session_name` to the restored root.
Only `active_stack_id` is persisted (`session_state.json`); the frozen state itself is read from the
stack's root session file (`stack_state`) — no registry rebuild, no envelope-file scan. Because a root
log rotates and mints a new session manifest while older manifests keep their older embedded captures,
the resolver (`_find_root_session_for_stack`) picks the **newest** capture by `stack_state.created_at`
(not the first sorted filename). A stale capture's referenced logs may already be aged away; letting it
shadow the live one refused the whole restore and dropped the idle fleet to legacy root-only replay
(BUG_0539).

**Append-tolerant integrity** (`prefix_sha256` over `bytes[:offset]`): a captured log reference stores
the byte `offset` and the sha256 of exactly `bytes[:offset]`. At restore, a log that has only **grown**
(`size ≥ offset` with a matching prefix hash) stays valid — appends are normal for a live fleet; a
**truncated, rewritten (same size, different bytes), or missing** log is refused. A legacy envelope with
no `prefix_sha256` falls back to the old strict `size == offset` + message-count comparison. On a valid
restore, `pool._reattach_instance_log` **materialises a NEW log file from the captured prefix** (truncated
to `offset`) and writes a `restored_from` provenance event, leaving the origin untouched — it never
restores onto a live log, which also removes the older-snapshot-after-newer-restore desync hazard.

**Dangling-call close on restore (Phase 5f):** a hard-killed log can end in an assistant
`function_call` with no matching result. `_inject_killed_tool_result` closes such calls in the
**active tail** (messages after the last compression marker) with a paired `Tool execution
skipped…` FUNCTION result, mirrored to the JSONL as a plain message. Calls *before* the last
marker are subsumed (never sent to the LLM) and are deliberately left open: closing them at the
conversation end produces a stray result the working set cannot pair, so the send-time sanitizer
drops it on every request (BUG_0475). The mirrored close must never carry a per-message
`metadata` key — that is the JSONL header-line shape, so readers would skip it as metadata and
the call would look unanswered again on the next reload.

**Corruption filtering:** `list_stacks` re-validates each embedded `stack_state` (schema + the
referenced-log integrity gate) and silently drops invalid entries from the UI; `load_boot_stack`
**fails open** (the pool is left untouched) when the persisted state is missing or its log gate fails.

**Compaction retires, not quarantines:** a context compaction (`_sync_logger_after_compression`) or an
L1→L2 consolidation rewrites the log's **first bytes in place**, so every pinned `prefix_sha256` for that
log goes stale *by design* — those saves are invalidated, not corrupt. Both pool-aware rewrite sites
call `snapshot.retire_snapshots_for_log(pool, log_inst.log_path)` right after the rewrite, which clears
the `stack_state` of every root session file whose embedded state references that log (one aggregate INFO).
The validator path is unchanged, so genuine tamper / truncation is still refused at restore. A retired agent
still recovers its full conversation on next boot: the embedded state goes, but the JSONL is the
source of truth, so restore falls open to `load_session_from_log` (only the stale KV checkpoint is lost).

**Delete-snapshot:** `delete_snapshot` clears the stack's embedded `stack_state` (root session file kept;
KV untouched); `delete_stack` removes a whole parked stack — its root session file — and
**refuses the active stack** (`ActiveStackDeletionError`, surfaced as HTTP 409); JSONL logs and KV are never touched.

---

## 5. Key Mechanisms

### 5.1 Smart Truncation

When tool results exceed reasonable length, the system truncates them before passing them to the LLM. This prevents a single tool output from consuming the entire token budget.

**How it works:**

1. After any tool executes (file read, shell command, web search), the result is checked against a configurable maximum length
2. If the result exceeds the limit, only the first N characters are kept with a truncation notice appended (e.g., "[Result truncated — X characters removed]")
3. The truncated result is logged to the JSONL file and added to the agent's conversation
4. The LLM receives context about what was omitted, allowing it to request additional chunks if needed

**Thresholds are configurable** in `PoolSettings`, typically set to keep tool results within 20-30% of the total token budget.

### 5.2 Context Compression

Context compression is how Agent Cascade manages conversations that grow beyond the LLM's context window. Instead of simply dropping old messages, it summarizes them into compact marker entries.

**The Marker Stacking Algorithm:**

```
Step 1: Compression Triggered
  Three trigger paths:
    a) Auto-trigger: token usage exceeds the force threshold (compression_force_threshold, default 96% of context window). A separate proactive path fires at 95% and a warning at 90%; the forced path is the one described here.
    b) Agent tool call: agent invokes compress_context() during conversation
    c) Supervisor command: user types /compress in the chat interface to manually trigger compression for any active agent instance

Step 2: Acquire Per-Agent Lock
  inst._compression_lock prevents concurrent conversation mutation

Step 3: Generate Summary
  Compress older messages into a human-readable summary
  Initial cut point covers compression_fraction of the active set's actual token context (cumulative get_message_stats tokens, not message count; falls back to legacy int(len*fraction) when token stats are unavailable)
  The cut then skips forward past ASSISTANT(tool_call)->FUNCTION pairs/chains so no tool protocol pair is split; downstream marker/offset placement is unchanged

Step 4: Insert Marker
  A COMPRESSION_MARKER message is inserted at the cut position in agent pool, `tail - cut_offset_from_tail` in JSON log
  In memory: [SYS][U0(first user message)][COMP1: "Summarized {([U0]/PrevMarker)[U1][A1]}"][U2][A2]
  In JSONL:  [SYS][U0][U1][A1][COMP1][U2][A2]  ← marker at original position

Step 5: Trim Working Set
  Discarded messages stay in the raw conversation + JSONL log (superset) — nothing is deleted
  The LLM working set is derived on the fly by slice_history_for_llm: first user message + stacked compressed summaries + recent tail

Step 6: Release Lock
  Agent continues with reduced working set
```

**Cumulative Compression Timeline:**

```
Initial state:       [SYS][U0][U1][A1][U2][A2]

After 1st compress:  Memory: [SYS][U0][COMP1: "Summarized U1,A1"][U2][A2]
                       JSONL:  [SYS][U0][U1][A1][COMP1][U2][A2]

More turns happen:   JSONL:  [SYS][U0][U1][A1][COMP1][U2][A2][U3][A3]

Feed to compressor: [COMP1][U2][A2]

After 2nd compress:  Memory: [SYS][U0][COMP1...][COMP2: "Summarized U2,A2"][U3][A3]
                       JSONL:  [SYS][U0][U1][A1][COMP1][U2][A2][COMP2][U3][A3]

Working set feeds to LLM: [SYS][U0][COMP1...][COMP2...][recent messages...]
```

NOTE: Agent memory and JSONL are NOT in full sync. the logs retain the full conversation history at all times. The rule is that the tail end past the last marker MUST be in sync at all times and have the EXACT same number of messages since the last compression marker.
All atomic operations on agent pool should be mirrored in the log AFTER they have changed the active message pool.

NOTE: Per OpenAI API rules, tool call pairs or parallel call chains must not be split by any other message types. Our marker insertion logic skips forwards past any of these pair (if it initial calculation lands in the middle of one) to ensure any of the `[Atc,F]` or `[Atc_1,Atc_2...Atc_n,F_1,F_2...F_n]` sequences are not split by our compression marker. Before the first `Atc` its always a safe insertion position.

**Overfeeding Protection — How Compression Avoids Its Own Token Budget:**

The compressor agent has a finite context window (default 125K tokens). To prevent sending more messages to the compressor than it can handle, the system uses a two-stage protection:

```
Stage 1: Rough Estimate Pre-Filter (core.py, ~line 126)
  - Read compressor's max_input_tokens from its LLM config
  - Reserve 90% for input messages (10% reserved for output generation)
  - Cap discard count using a rough estimate of ~5 chars/token

Stage 2: Actual Token Count Verification (core.py, after target messages assembled)
  - After selecting target messages to send to the compressor:
    a) Count ACTUAL tokens of each target message using qwen tokenizer
    b) Add estimated prompt overhead (~150 tokens for system + compression prompt)
    c) If an existing summary marker exists, count its token content too
    d) Compare total against available_for_messages (90% of compressor's context window)

  TRUE Overfeeding Detected → Compression fails gracefully:
    - Agent is terminated with a clear error message showing exact token counts
    - This means the agent's context is filling faster than compression can reduce it

Safety Net (handler.py, default 100 compressions):
  - A high-threshold counter guards against infinite loops if token counting fails silently
  - Configurable via env var: AGENT_CASCADE_DEFAULT_COMPRESSION_MAX_ATTEMPTS (default 100)
```

**On Session Reload (crash recovery):** The system performs a single forward pass through the JSONL file and rebuilds the in-memory `conversation` from the FULL raw log — it does not stack markers or cull at load time. The LLM working set is then derived on the fly from that raw conversation by `slice_history_for_llm` (stack the markers in order, keep the first user message, and take the tail after the last marker), exactly as it is during a live session. No backward scanning or complex reconstruction is needed, and no separate stacked "working set" copy exists in memory.

#### 5.2a Hierarchical Consolidation (L2)

When an agent accumulates many compression markers over a long session, the markers themselves become a token burden. L2 consolidation merges older markers into a single higher-level summary, reducing marker count while preserving all raw message history in the JSONL log.

**Trigger:** After every successful `compress_context()` call (L1), the system checks the agent's current markers. Consolidation triggers automatically when **either**:
- Marker count meets or exceeds `COMPRESSION_CONSOLIDATION_THRESHOLD` (default **8**, env: `AGENT_CASCADE_COMPRESSION_CONSOLIDATION_THRESHOLD`), **or**
- At least 3 markers are present and their combined token count exceeds `max(COMPRESSION_MARKER_PILE_MIN_TOKENS, effective_limit * COMPRESSION_MARKER_PILE_TOKEN_BUDGET_PCT / 100)` (defaults **10%** of the effective window, floor **2000** tokens; `0` disables the size trigger). This bounds the resident L1 marker pile on small-window endpoints before it can trigger a compression avalanche.

Consolidation failure is **non-fatal** — normal compression has already succeeded; markers will be consolidated on the next cycle.

**Strategy:** All markers except the newest are consolidated into one L2 marker. The newest marker is preserved because it represents the most recent summary boundary and may reference context not yet superseded.

```
Before consolidation (8 markers):
  Pool:  [SYS][U0][M0][raw...][M1][raw...][M2][raw...][M3][raw...][M4][raw...][M5][raw...][M6][raw...][M7][tail...]
  JSONL: [SYS][U0][raw...][M0][raw...][M1][raw...][M2][raw...][M3][raw...][M4][raw...][M5][raw...][M6][raw...][M7][tail...]

After consolidation:
  Pool:  [SYS][U0][L2(M0..M6)][raw...][M7][tail...]
  JSONL: [SYS][U0][raw...][L2(M0..M6)][raw...][M7][tail...]
                          ↑ M1..M6 marker lines removed; raw segments between them preserved
```

**Pool mutation (authoritative):**
1. Extract summary text from each of the N-1 markers being consolidated (parsing `<context_summary>` tags). If no valid summaries are extracted, consolidation aborts entirely (no partial writes).
2. Token-size guard: if total summary tokens exceed `COMPRESSION_MAX_CONSOLIDATION_TOKENS` (default **100,000**, env: `AGENT_CASCADE_COMPRESSION_MAX_CONSOLIDATION_TOKENS`), abort to prevent compressor failure.
3. Invoke the Compressor agent with a consolidation-specific prompt (summarize summaries, not raw messages; keep chronological/important events, drop details). Each summary in that input is labelled with the **start timestamp** of the window it covers, so multi-day sessions keep their date anchors in the consolidated narrative.
4. Build new L2 marker via `build_consolidation_marker_message()` — header reads `"L2, <first start> → <last end>, <caption>"` when ranges are known (the caption is the segment's topic label, collapsed to one line and length-capped for the header; it is stored verbatim in the marker's `<l2_caption>` body block).
   - **Time range:** the span is positional — the **first** consolidated marker's covered-window start → the **last** consolidated marker's covered-window end. It is read via `get_marker_time_range()`, which prefers the marker's explicit `summary_start_ts`/`summary_end_ts` fields, then the header interval (JSONL-reload fallback), and only falls back to `msg.ts` as a degenerate point for legacy markers. `msg.ts` is the marker's **creation/completion** time (the window's END) and must never stand in for the start; doing so collapses a multi-day span on every consolidation hop.
   - The L2 marker itself stores the resulting `summary_start_ts`/`summary_end_ts`, so a later L2→L2 hop preserves the original start (these fields, like `ts`, are excluded from dumps and never sent to a provider).
   - **No task carry-forward:** the L2 marker never appends a `<last_supervisor_task>` block. Only L1 markers preserve the verbatim last supervisor task of their discarded window; any task found in the consolidated markers is already superseded by the live conversation, so inheriting it into the roll-up would misrepresent the current instruction.
5. Under `_compression_lock`: re-read pool state (defensive against concurrent changes), re-verify threshold still met, then rebuild conversation:
   - Replace the **first** consolidated marker's position with the new L2 marker.
   - Remove all **intermediate** markers (positions 1..N-2 of the consolidation set).
   - **Preserve all raw message segments** between markers — only marker messages are removed/replaced.
6. Update via `rebuild_conversation()` (atomic).

**Post-consolidation data-integrity review (advisory, L2 only):** When
`COMPRESSION_REVIEWER_ENABLED` is on (default), the Phase-2 summary is audited before it is spliced.
The auditor is a **separate Compressor agent instance** — not a dedicated soul — launched through the
same system-agent path as consolidation, with **all tools disabled** and `max_turns=1`
(`COMPACTION_REVIEWER_MAX_TURNS`). Its review role and `[PASS]` / `[LOSS: itemA, itemB, ...]` verdict
contract are carried in `COMPACTION_REVIEWER_PROMPT` (`dna.py`) because the Compressor soul is
summarizer-oriented. On `[LOSS: ...]` the gate re-runs consolidation up to
`pool.settings.compression_review_max_retries` times (default **2**, live-configurable), pinning the flagged items verbatim
(`preserve_items`) and keeping the best-so-far (fewest flagged items; ties → latest). The gate is
**advisory/fail-open**: a reviewer launch error, a malformed verdict, or retry exhaustion never
blocks compaction — the best available summary is spliced (exhaustion logs an error + telemetry).
`COMPRESSION_REVIEWER_ENABLED=False` disables the gate entirely, making consolidation byte-identical
to the pre-gate path.

**JSONL sync (non-fatal, best-effort):**
After pool mutation succeeds, `_consolidate_markers_in_jsonl()` is called (outside the compression lock):
1. Reads the full JSONL file from disk.
2. Determines which marker in the JSONL corresponds to the newest marker in the **pool state** by matching content. The newest L1 marker may not yet be in the JSONL (it will be appended later by `reset_history`), so this step can yield "not found."
3. Applies `filter_jsonl_for_consolidation()`:
   - If the newest pool marker IS in the file: first marker before it → **replaced** with the new L2 marker; intermediate markers (M1..M6) → **removed**; the matching last marker (M7) → **kept as-is**.
   - If the newest pool marker is NOT yet in the file: ALL markers currently in the file are consolidation candidates — first → replaced with L2, rest → removed. The newest L1 will be appended later by `reset_history`.
   - All non-marker (raw) messages → **always preserved** in both cases.
4. Rewrites the entire JSONL file atomically (single write under `_write_lock`).
5. Updates internal logger tracking to match new pool state.

If JSONL sync fails, a warning is logged: "pool is authoritative; JSONL will be corrected on next compression." The pool remains correct regardless.

**Chaptered logs (`LOG_CHAPTERS_ENABLED`, default OFF):** When enabled, consolidation becomes a
**chapter boundary** instead of an in-place JSONL rewrite. The legacy
`_consolidate_markers_in_jsonl()` + session-spine archive steps are skipped entirely and
`_rotate_chaptered_log()` runs under the same `_compression_lock` right after the pool mutation:

1. **Append + seal.** The new L2 roll-up marker is appended to the current log (append-only — no
   raw line is ever removed), then the file is sealed in place: line-1 metadata gains
   `sealed: true` + `chapter_of: <session_id>`. `is_sealed_chapter()` identifies a chapter by
   that line-1 flag; chapters stay **top-level** in the instance log dir (never in a subdir),
   distinguished from a live head only by the flag.
2. **Fresh head.** A new top-level `<class>_<instance>_<stamp>.jsonl` is written atomically with
   exactly the post-consolidation working set (SYS + L2 + kept newest marker + raw tail). Its
   metadata carries `original_log_path`, the folder/priority snapshots, and one `l2_spine`
   entry whose `file` **is the sealed chapter** (no `spine/*.jsonl` artifact in this mode).
3. **SYS refresh.** Non-stable classes get the `- Your log Path:` bullet rebuilt to the new head
   (stable classes never carry it and never consolidate).
4. **Session-file repoint.** The manifest's `active_log_path` moves to the new head,
   `chapter_log_paths` gains the sealed chapter, and `l2_spine`/`caption`/`display_name` are
   refreshed. Because session listing is manifest-only, chapters are never listed as sessions;
   the FTS indexer enumerates `active_log_path` + `chapter_log_paths`, so sealed chapters are
   still searchable. `resolve_session_file()` is rotation-aware (the head's stem differs from
   the immutable `session_id`, so it resolves via `active_log_path`).
5. **Snapshot retirement.** Sealing rewrites line-1, which sits inside any pinned prefix, so
   states captured against the sealed log are retired (they would fail validation; the agent
   falls open to the full-lineage JSONL loader). The next capture pins the new head.

On re-point failure the in-memory/on-disk seal is rolled back (`_unseal_after_failed_rotation`) so
a crash can never leave a sealed-but-live log; the handler's post-compression in-place sync then
reconciles the original file. With the flag OFF the path is byte-for-byte the legacy in-place
rewrite described above.

**Recursion guard:** A module-level `_consolidating_agents` set (protected by `_consolidation_lock`) prevents re-entry. If `compress_context()` is called for an agent already undergoing consolidation, the consolidation step is skipped. The guard is cleared in a `finally` block.

**L2 markers are still markers:** The L2 marker starts with `COMPRESSION_MARKER` and contains `<context_summary>` tags, so it counts toward the threshold on future consolidations. This means repeated long sessions can produce L2→L3-style consolidation (the header remains "L2" cosmetically; there is no depth tracking yet).

**Invariants:**
- A marker leaves the LLM working set **only** when its covered window is represented elsewhere — either subsumed by a covering L2 roll-up or archived to the session spine (`slice_history_for_llm` preserves all un-subsumed, un-archived markers).
- Raw messages are **never deleted** from JSONL by consolidation — only redundant marker lines are removed (legacy mode) or left untouched in an append-only sealed chapter (chaptered mode).
- The tail past the last (newest) marker is **never touched**.
- Pool and JSONL may diverge in message count (pool has fewer due to discarded raw segments from L1; JSONL retains full history), but the tail-past-last-marker invariant holds in both. In chaptered mode the live head starts as exactly the working set; the sealed chapter retains the full prior lineage.
- Consolidation reduces marker count from N to 2 (one L2 + one kept newest), far below threshold — no re-trigger until 6 more L1 compressions occur.

#### 5.2b Self-Compression UI Projection

Same-agent L1 self-compression (`compression/self_compressor.py`) runs an ephemeral LLM turn on the live instance without touching `instance.conversation` or the JSONL log (BUG_0631 no-persist invariant). To make that turn visible without mutating persisted state, it installs a UI-only overlay on the instance (`instance._ui_projection`, a dict containing `messages` and `kind`):

- `messages` is the projected post-cut history: head boundary (`SYS`/`U0`/markers/ToC) + kept tail `view[cut:]` + the appended `SELF_COMPRESS_PROMPT` user message.
- The growing assistant summary stays in the engine's normal `_streaming_responses`. Each ephemeral `None` tick is throttled by `STREAM_UPDATE_MIN_INTERVAL_SEC` and pushed through the engine's `StreamPublisher`.
- The first push (before the ephemeral call, with partials cleared) is a non-partial full frame, so the client rolls its displayed history in place to the kept tail and appends the compression prompt. Later ticks are partial frames that splice the live summary.
- `state_builder._serialize_instance` reads the overlay instead of `slice_history_for_llm(conversation)` while active; `_serialize_instances_incremental` includes a projection identity tag in the version tuple so activation/clear forces serialization even though the raw conversation is unchanged. The committed-prefix cache is bypassed while a projection is active.
- In `finally` the overlay and `_streaming_responses` are cleared under `_compression_lock`. On success the existing post-compression `push_periodic_update` paths paint the trimmed marker+tail history (shrink => `is_partial=False`). On failure/fallback one restore frame is pushed immediately so the projected view does not linger while the legacy Compressor runs.

### 5.3 Loop Detection & Recovery

Agent Cascade uses two complementary loop detection systems: one operates at the turn level (inter-turn), and the other operates in real time during LLM streaming (intra-generation).

#### Inter-Turn Loop Detection (Two-Tier: Exact + Fuzzy)

Agents can get stuck in repetitive behavior patterns — requesting the same tool repeatedly, producing similar responses, or cycling through failed attempts without making progress. Detection runs **inline** inside `ExecutionEngine._pre_llm_checks()` (in `engine/llm_call.py`); it is no longer raised as an exception to a consumer. Two tiers run in priority order:

> The old single matcher `agent_cascade/loop_detection.py` (window 40 / max period 20) was removed in the 2026-08 two-tier redesign. That module is now a **deprecated backward-compatibility stub**. `LoopDetectedError` still exists there but is **no longer raised by production code** — it is kept only because `api_integration_pkg/runner.py` and existing tests import it.

**Tier 1 — Exact matcher (rollback):** `agent_cascade/exact_loop_detect.py`

- `detect_exact_loop(messages)` scans a window of the last **60** non-SYSTEM messages (minimum 6) for a contiguous, byte-for-byte repeating period of length **1 up to 12**. SYSTEM messages are skipped while collecting the window and do not count toward the 60-message limit; collected messages keep their absolute indices into the full list so `pop_count` stays aligned.
- Features are role + content signatures; FUNCTION features are wrapper-stripped so tool calls compare on their canonical content.
- Starts are scanned **newest-first** from the end of the window; at a given start the shortest matching period wins, so the most recent loop is reported and popped (an older shorter-period match cannot pre-empt a newer longer-period loop at the tail).
- Guards carried over from the old detector: skip length-1 FUNCTION/USER periods, skip all-FUNCTION periods, contiguity required.
- On a hit it returns `(reason, pop_count)` — the number of trailing messages to remove so that exactly one occurrence of the period remains.
- Gated by `loop_exact_rollback_enabled`. An exact hit returns **before** Tier 2 runs, so it has priority.

**Tier 2 — Fuzzy tool-call detector (warning-first):** `agent_cascade/tool_loop_detect.py`

- `detect_tool_loop(messages)` scans trailing runs of (function_call, function_output) pairs. Pairs are extracted FIFO from the recent message window: consecutive ASSISTANT `function_call` messages (parallel tool calls) each enter a pending queue and FUNCTION outputs pair with the oldest pending call; interleaved prose / USER / SYSTEM messages are ignored.
  - **Layer 1:** ≥5 trailing same-action pairs with byte-identical or terminal-error outputs (e.g. async-shell polling loops).
  - **Layer 2:** ≥6 trailing same-tool failing pairs whose argument cores are near-duplicate (similarity ≥ `tool_loop_sim_threshold`, default 0.95 from `TOOL_LOOP_SIM_THRESHOLD`) and share an identical failure class.
- This tier is **advisory**: it emits a warning by default. After a warning, Tier 2 re-arms when the fuzzy pattern stops matching or after `FUZZY_WARNING_COOLDOWN_TURNS` (3) turns. A full rollback happens only when `tool_loop_fuzzy_rollback_enabled` is set (**default off**, `settings.py`) **and** the global `auto_rollback_on_loop` toggle is on, escalating after the pattern persists for `FUZZY_ESCALATION_TURNS` (2) turns. With `auto_rollback_on_loop=False` Tier 2 stays warning-only (no escalation countdown is armed and no escalation rollback can fire).
- Gated by `loop_fuzzy_warning_enabled` AND the legacy kill switch `tool_loop_detection_enabled`.

Both tiers are skipped on the turn immediately after a compression, because compressed state concentrates patterns that false-positive easily.

**Loop-detection state lifecycle:** The per-run state (`_loop_rollback_count` and the Tier-2 fuzzy fields `_fuzzy_warn_armed` / `_fuzzy_warn_last_turn` / `_fuzzy_escalation_armed`) is reset at every run start in `RunLoopMixin._run_preflight`, because `_current_turn` restarts each run (a stale `_fuzzy_warn_last_turn` would otherwise yield a negative turn delta and silently suppress new-run warnings). `AgentInstance.reset_conversation()` clears the fuzzy state at the session boundary, the post-compression suppression branch in `_pre_llm_checks` resets the rollback counter and all fuzzy fields, and fleet snapshots persist/restore these fields.

**Recovery (exact tier):**

```
Exact Loop Detected in _pre_llm_checks()
   │
   ▼
┌───────────────────────────────────┐
│ auto_rollback_on_loop?            │ ← If False: log + continue to the LLM call (no rollback)
└───────────┬───────────────────────┘
            │ True
            ▼
┌───────────────────────────────────┐
│ _inline_rollback_and_hint()       │ ← engine/compression_exec.py
│ pool._rollback_instance(pop_count)│   Pops N messages, clears caches, syncs logger
└───────────┬───────────────────────┘
            │
            ▼
┌───────────────────────────────────┐
│ Inject Corrective Hint            │ ← Random message from LOOP_FEEDBACK_MESSAGES
└───────────┬───────────────────────┘
            │
            ▼
┌───────────────────────────────────┐
│ Enforce max_auto_rollbacks        │ ← pool.settings.max_auto_rollbacks (default 5; -1 = unlimited)
│ rollbacks > limit → terminate     │   Terminates this instance (and its children), not the pool
└───────────────────────────────────┘
```

**Safety Guarantees** (enforced in `pool/rollback.py::_rollback_instance`):

- Never removes the SYSTEM message or the first USER message (conversation core)
- Refines the pop count to avoid leaving dangling tool calls at the cut boundary
- Bounded by `max_auto_rollbacks` (default 5); beyond that the instance is terminated with a diagnostic that names the detected pattern

#### Intra-Generation Loop Detection (Inner Loop Detector)

While inter-turn detection catches repetitive patterns across completed turns, the inner-loop detector operates in real time during LLM streaming, catching degenerate output before the model wastes excessive tokens. A fresh `InnerLoopDetector` is created for each LLM-call attempt; each streaming delta is fed via `InnerLoopDetector.feed(delta)` (`agent_cascade/inner_loop_detect.py`), which returns `None` or a loop-event dict `{loop, reason, score}`.

> The earlier scoring-based design (five signals — sentence / n-gram / block repetition, entropy collapse — accumulating toward a 300-point threshold) was removed in the Phase 3 cleanup. The `InnerLoopSettings` dataclass still exists, but its scoring fields are deprecated and unused.

**Active detection modes** (in priority order, per `InnerLoopDetector.feed`):

| Mode | Mechanism | Trigger |
|------|-----------|---------|
| Max-chars guard | Counts total characters fed (including whitespace-only chunks) | Total chars ≥ `default_max_chars` (default 40960; production uses pool `loop_max_chars`, default 60960) — force-triggers when `loop_max_chars_enabled` |
| Character run | Consecutive identical characters | A run longer than `char_run_limit` (default 129) — strong signal, returns immediately |
| Two-phase semantic loop | `TwoPhaseLoopDetector` (`two_phase_loop_detect.py`) | An n-gram occurrence count reaching `loop_suspicion_threshold` (default 7) confirmed by `loop_confirm_required` exact matches (default 5); a `loop_cooldown_feeds` (default 50) cooldown follows a failed confirmation |

The two-phase detector only starts evaluating once accumulated output reaches `default_min_chars` (default 4000); the character-run and max-chars guards run from the first chunk.

During a two-phase cooldown, only the n-gram suspicion scan is suppressed: each feed's text is still appended to `tail_buffer` and tokenized/offset-tracked so the buffers remain contiguous and a later confirmation sees the full output stream.

**How It Works:**

```
LLM Streaming Delta Arrives
   │
   ▼
┌───────────────────────────────────┐
│ inner_loop_detect_enabled?        │ ← Gated by pool.settings.inner_loop_detect_enabled
└───────────┬───────────────────────┘
            │ True
            ▼
┌───────────────────────────────────┐
│ InnerLoopDetector.feed(delta)     │ ← Fresh instance per LLM-call attempt
└───────────┬───────────────────────┘
            │ returns loop event
            ▼
┌───────────────────────────────────┐
│ save_loop_sample(...)             │ ← Debug sample under workspace/logs/loop_samples/
│ _abort_llm_stream(...)            │   Stop generation immediately
└───────────┬───────────────────────┘
            │
            ▼
┌───────────────────────────────────┐
│ raise CharacterRunDetected        │ ← "inner_loop: ..."; once the bounded retry
│   retry budget = retry_max_attempts   │   budget is spent, "inner_loop_exhausted" instead
└───────────────────────────────────┘
```

**Separate safety net:** independently of the detector, a max-output-token guard aborts the stream and raises `MaxTokenExceeded` if generated output exceeds the configured token budget — a backstop if the detector misses a loop.

**Configuration:** all tunables live in the `InnerLoopSettings` dataclass in `settings.py` (character-run limit, max-chars guard, two-phase suspicion / confirm / cooldown thresholds, min-chars activation). The `inner_loop_detect_enabled` toggle gates the whole feature (all detection modes) and takes effect on the next streaming chunk.

On terminal inner-loop exhaustion (`inner_loop_exhausted`) the engine fires a max (0.99) forced compression as a last-resort fallback before yielding the terminal error message — bounded by the forced-compression cooldown and cap, and the message is annotated only when that compression actually ran.

### 5.4 Parallel Execution

Agents can spawn sub-agents that run concurrently in a background thread pool, allowing the system to perform multiple independent tasks simultaneously. **All `call_agent` invocations use an async-by-default path**, with automatic fallback to synchronous execution when necessary to prevent deadlocks.

**How It Works:**

```
Agent A calls: call_agent(agent_class="researcher", instance_name="Researcher1",
                          task="Find latest info on X")
       │
       ▼
┌───────────────────────────┐
│ ExecutionEngine           │
│ _handle_call_agent()      │
└───────────┬───────────────┘
            │
            ▼
┌───────────────────────────┐
│ Check if caller holds     │ ← tool_dispatcher.py (_run_child_sync / _run_child_async decision)
│ a concurrency slot?       │ (detects deadlock risk)
└───────────┬───────────────┘
            │
    ┌───────┴───────┐
    │ YES           │ NO
    ▼               ▼
┌──────────┐    ┌───────────────────┐
│ _run_    │    │ _run_child_async()│
│ child_   │    │ → pool.           │
│ sync()   │    │   register_async  │
│ (direct  │    │   _call()         │
│ execution,│   └────────┬──────────┘
│ no thread│             │
│ pool)    │             ▼
└──────────┘    ┌───────────────────┐
                │ AsyncToolRegistry │
                │ (async_tools.py)  │
                └────────┬──────────┘
                         │
                         ▼
                  ThreadPoolExecutor
                   submits to background
                   thread
                         │
                         ▼
                   New thread runs:
                   ExecutionEngine.
                   run() loop
                         │
                         ▼
                   On completion:
                   pool.drain_async_results()
                   → [Parallel Agent ...] messages
```

**Key Details:**

- All `call_agent` invocations go through the async path via `register_async_call()` (in `pool/slots.py`) → `AsyncToolRegistry` → `ThreadPoolExecutor` by default
- **Automatic sync fallback**: If the caller already holds a concurrency slot, `_run_child_sync()` is invoked directly (no thread pool) to prevent deadlock — this occurs when the same thread would otherwise hold the semaphore while trying to spawn a child that also needs it (the sync/async decision in `tool_dispatcher.py`). The sync child yields the caller's slot through the shared `yield_caller_slot()` three-path helper (in `slot_yield_utils.py`, the same helper used by Security/Compressor yields): a normal yield when the caller holds a live `_slot_release`, a force-release when the callback was cleared but the pool still lists the caller (leaked/phantom permit), and a skip when there is nothing to yield. The `finally` re-acquire is gated on whether a yield actually happened; on the skip path the caller's activity is re-stamped instead of re-acquiring, so a phantom-held permit cannot self-deadlock.
- **Concurrency control** is enforced by `EndpointScheduler` per API endpoint:
  - `concurrency_limit = -1`: unlimited (no scheduling)
  - `concurrency_limit = 0`: sequential — agents run one at a time; all seq endpoints share the same slot to avoid cache trashing
  - `concurrency_limit = N>0`: up to N agents can run simultaneously on that endpoint
- Slot acquisition happens via `_acquire_slot()` (in `pool/slots.py`) → `router.scheduler.acquire()`. The wait is normally the live dead-man's-switch activity window (hard cap `max(6×window, 60)`), so a healthy holder that shows signs of life never kills its waiters. Lightweight advisors (Skill Advisor, AFK Admin reviewer — the AFK idle-oversight loop, §5.10) run synchronously on the caller's thread, so they pass a per-instance `_slot_acquire_timeout` (set in `advisor_runner.py`) that `_acquire_slot()` honors as a plain fixed wait (both timeout and hard cap collapse to `min(window, override)`), strictly below `holder_dms_window_s`, so a saturated pool makes the advisor fail fast to basic matching rather than converge with the holder-DMS deadline.
- The caller continues its turn and transitions to **SLEEPING** at end-of-turn if pending async calls exist. It wakes up to drain results from `pool.drain_async_results()`, which returns `[Parallel Agent ...]` prefixed messages
- Completion is communicated via the message queue system — the caller drains its queue on the next iteration and sees the result
- If the pool reaches capacity, new requests block until a slot opens (via endpoint slot acquisition)
- The `active_stack` tracks which agents are currently running for UI rendering and concurrency counting

**Effort notch & auto-effort (BUG_0413):** every agent run carries an **effort notch** — `low` / `medium` / `high` / `ultra` (BUG_0380) — that caps the run's turns, the nested sub-agent depth it may spawn, and the agent-budgeting gate. The notch is set manually via the Web-UI **Effort** dial (Telegram command is BUG_0412) and stored on the pool as `settings.effort_level`. **Auto-effort mode** (config-gated, **default OFF**) adds automatic per-dispatch selection: on a fresh `call_agent` child, `lifecycle_manager.propagate_settings` calls `effort_estimator.apply_auto_effort`, which estimates the task's difficulty (0..1) and writes a per-instance `effort_level_override` for that run. The estimator is **classifier-first** (one bounded decision-model call, reusing the skill-selector endpoint) with a **zero-cost deterministic heuristic** fallback (prompt length, step count, scope, blast radius). The manual dial is a **ceiling** by default (`AUTO_EFFORT_RESPECT_MANUAL_CEILING`), so auto never exceeds it. All four notch readers (turn clamp in `run_loop`, nesting cap in `tool_dispatcher`, the budgeting gate in `lifecycle_manager`, and the auto-skill suppression gate in `auto_skill`) resolve through the single `settings.effective_effort_level(pool_level, instance)` so they never disagree. With the toggle OFF the estimator is never invoked and `effective_effort_level` returns the pool notch — behavior is byte-identical to the pre-feature engine. The chosen notch + score are logged one `[AUTO-EFFORT]` INFO line per dispatch and persisted in the instance snapshot so a stack swap / session restore keeps the run's notch. The feature is switchable both ways: the settings-panel **Auto Effort** checkbox and the sidebar **Effort** dial's **Auto** option (a UI-only value, never sent as `effort_level`; selecting it enables `auto_effort_enabled`, selecting a concrete notch disables it and applies that notch). The sidebar caption shows `Auto ≤ <notch>` with the ceiling's caps. Turning the toggle OFF clears `effort_level_override` on the next `call_agent` dispatch (`propagate_settings` reuse branch), so a warm instance cannot keep a stale auto notch. **Classifier failure is not treated as "trivial":** if the classifier endpoint is missing, times out, abstains, or returns an answer outside `trivial|standard|hard`, the dispatch selects the configurable `AUTO_EFFORT_FALLBACK_NOTCH` (env `AGENT_CASCADE_AUTO_EFFORT_FALLBACK_NOTCH`, default `high`) instead of the heuristic score — a failed estimate must not silently down-shift the fleet. The manual dial still clamps the fallback, and the heuristic is used only when `auto_effort_estimator='heuristic'` is chosen explicitly.

### 5.4.1 Async Tool Architecture

Async tools allow Agent Cascade to initiate long-running operations that execute independently of the main agent loop. This architecture ensures that the agent remains responsive while background tasks progress, providing a mechanism for monitoring, controlling, and receiving results from operations that would otherwise block execution.

**Core Operation Pattern: Launch → Track → Notify**
The async lifecycle follows a three-stage pattern designed to decouple operation execution from agent interaction:

1. **Launch**: The agent invokes an async tool (e.g., `shell_cmd`). The tool initializes the background process and immediately returns a unique `tool_id` to the agent. This ID serves as a handle for all subsequent interactions.
2. **Track**: A dedicated tracker thread is spawned to monitor the operation. This thread runs independently of the agent loop, capturing output streams and monitoring process state (running, completed, failed).
3. **Notify**: The tracker thread delivers updates to the agent via async messages injected through the pool's message queue system. These messages can be triggered by timers (heartbeats), specific events (completion/error), or manual requests from the agent.

**Output Delivery Model (No Duplication)**
To prevent redundant data delivery across multiple notification mechanisms, Agent Cascade employs a position-indexed output buffer:

- **Separate Buffers**: Output is captured in separate stdout and stderr line lists within the task state object. When reading for delivery, these are combined into a single ordered list.
- **Position Tracking**: The system maintains a `last_heartbeat_sent_pos` pointer, which is a line index into the combined output list indicating how many lines have been delivered to the agent.
- **Consumptive Reads**: Any mechanism that retrieves output—be it an automatic heartbeat, a manual `__status` call, or a final completion message—reads all lines from the current position onward and advances the pointer to the end of the available buffer.
- **Result**: Each line of output is delivered exactly once, regardless of which notification trigger occurs first.

```text
[ Buffer: ["Line 1", "Line 2", "Line 3"] ]
  ^ (last_heartbeat_sent_pos = 0)

-- Heartbeat Triggered --
  Agent receives: Line 1, Line 2
  Pointer updates: [ Buffer: ["Line 1", "Line 2", "Line 3"] ]
                              ^ (pos = 2)

-- Agent calls __status --
  Agent receives: Line 3
  Pointer updates: [ Buffer: ["Line 1", "Line 2", "Line 3"] ]
                                         ^ (pos = 3)
```

**Agent Interaction Commands**
Agents interact with running async operations using a specialized set of control commands passed as arguments to the tool.

Core Framework Commands:

- `__status`: Performs a manual heartbeat check. Returns the current operation metadata (e.g., PID, elapsed time) and any output accumulated since the last read.
- `__kill`: Terminates the background process immediately.
- `__heartbeat=N`: Adjusts the frequency of automatic status updates (in seconds).
- `__ctrl_c`: Sends an interrupt signal to the process (SIGINT), allowing for graceful termination of interactive tasks.

Tool-Specific Commands:

- `__wait` (shell_cmd only): Briefly blocks the agent's next turn to poll for new output or completion, useful for timing-sensitive operations. This is a convenience command implemented by shell_cmd and not part of the core framework.

**Early Detection Optimization**
To minimize latency for short-lived operations, the system implements early detection:

- **Synchronous Completion**: If an operation completes during the launch phase (before the tracker thread is fully initialized), the result is returned immediately in the launch response, bypassing the async lifecycle entirely.
- **Immediate Output**: Operations that produce output during the launch sequence include that output in the initial response rather than waiting for the first heartbeat.
- **Pointer Advancement**: When early output or completion is detected during launch, the `last_heartbeat_sent_pos` pointer is immediately advanced past those lines. This ensures that subsequent heartbeats do not re-send the initial output.
- **Race Condition Prevention**: Event-based synchronization ensures that if an operation completes while the tracker thread is starting, the completion signal is captured and delivered correctly without duplicate output or missed events.

**Design Principles for Future Async Tools**
When implementing new async capabilities, adhere to these constraints:

- **Unique Identity**: Every async operation must generate a unique `tool_id` scoped to the session.
- **Daemon Threads & Cleanup**: Tracker threads must be daemon threads so they do not block system shutdown. These threads should be joined before the task is removed from the registry to ensure clean resource release.
- **Position-Based Consumption**: All output must be read via a line-index pointer to guarantee exactly-once delivery across heartbeats, status checks, and completion messages.
- **Agent Agency**: The agent must always maintain the ability to query, modify, or terminate any running operation it launched.
- **Resource Cleanup**: Tools must implement mechanisms to clean up background processes and threads upon completion or termination to prevent resource leaks.

**Concrete Example: `shell_cmd`**
The `shell_cmd` tool implements this architecture by launching a subprocess via `subprocess.Popen`, spawning a tracker thread that reads stdout/stderr non-blockingly, updating a shared state object with output and process metadata, and responding to agent commands by querying this shared state and advancing the read pointer. It also provides the `__wait` convenience command for polling behavior.

### 5.5 Halt / Resume / Terminate

Any agent instance can be held or resumed at any time from the WebUI. This is useful when a user wants to intervene, redirect an agent, or wait for approval on a security check.

Two distinct signals exist and they must not be conflated:

- **Global pause** (`pool.pause()` / `_paused` Event) is pool-wide and cooperative: it never
  touches the per-instance halt sets. Agents keep their run and their stream; only the
  tool-dispatch gate (`_wait_until_resumed`) parks them.
- **Per-instance halt** lives in `pool._halted_instances` (refcounted via
  `_manual_halt_refcount`), with two flavours:

| Flavour | Extra state | Effect on the running turn |
|---------|-------------|----------------------------|
| **Compression-halt** (quick-job endpoint contention) | also in `pool._compression_halted`, with a per-name wake Event in `_compression_wake_events` | **Suspension**: the engine's `_is_terminal_stop` excludes it; `_wait_for_compression_to_clear` saves KV, releases the endpoint slot, waits on the wake Event, then re-acquires the slot, restores KV and continues the run in place. The turn currently streaming is allowed to finish; its uncommitted output is re-issued after resume (the turn is not committed mid-suspension, so no tool can double-fire). |
| **Manual halt** | `_halted_instances` only (no compression claim) | **Terminal for the current run**: used by the compression-corruption guard, the security-advisor timeout, and the stack-swap park (which force-halts every member). The WS consumer loop in `run_agent_unified` ends the run on it. |

```
Halt (compression, e.g. /quick):
  pool.halt_instances_by_names(names)       # adds _compression_halted + wake Event
    │
    ▼
  Engine reaches its next post-stream / pre-tool / pre-LLM checkpoint
    │
    ▼
  _wait_for_compression_to_clear:
    save KV → release slot → wait on wake Event → re-acquire slot → restore KV
    │
    ▼
  pool.resume_instances_by_names(names)     # drops one ref per name; last ref clears
                                            # the flags and SETS the wake Event
    │
    ▼
  Engine continues the same run in place

Halt (manual):
  pool.halt_instance(name)                  # _halted_instances only
    │
    ▼
  run_agent_unified's stop check ends the run; a later run is a fresh turn
```

Because a compression-halt is a suspension, the WS consumer loop
(`run_agent_unified.run_agent_thread_unified`) treats **only a manual halt** as terminal —
treating a compression-halt as a stop there would close the engine generator mid-turn and
leave the instance IDLE with no thread for the resume Event to wake (a stranded root).

**When Halt Is Used Automatically:**

| Scenario | What Gets Halted | Why |
|----------|-----------------|-----|
| Quick job (`/quick`) endpoint contention | Holders + waiters of the job's endpoint slot | Frees foreground capacity for the solo job |
| Compression (corruption guard) | Target agent only (manual halt) | Prevents concurrent conversation mutation |
| Security Review timeout | Security advisor (manual halt) | Abandons a verdict that missed its deadline |
| System Shutdown | All instances | Emergency stop via `_stopped_event` |

**Global Terminate:** The pool has a `_stopped_event` that, when set, halts all active agents. This is used for emergency shutdowns or session termination.

### 5.5.1 Stop Cancellation of In-Flight Shell Commands

A user Stop (`do_stop()` → `pool.stop_session()`) sets `pool.stopped`, but a **sync** `shell_cmd` blocks inside `proc.wait(timeout=...)` and cannot observe phase-boundary checks. Without help it keeps running for its whole timeout and later returns a stale result into the next turn (BUG_0285 — a 300 s pytest run survived Stop and its timeout result was misattributed to a newer command).

`ShellMixin.execute_shell_command` therefore runs a small watcher thread while it waits:

- Every `SHELL_STOP_POLL_INTERVAL` seconds (default 0.5; `AGENT_CASCADE_SHELL_STOP_POLL_INTERVAL`, `0` disables the watcher) it checks two signals via `_sync_shell_superseded()`:
  - `pool.stopped` is `True` (user pressed Stop), or
  - `pool._run_generation` changed since launch (Stop followed by a new turn — `_start_gen_thread` clears `pool.stopped` almost immediately, so the generation bump is the durable signal).
- On cancellation it kills the whole process tree through the same `_terminate_shell_process()` used by the timeout path and the call returns a distinct message: `ERROR: Command cancelled — the user pressed Stop (elapsed Ns)...` (never the `Command timed out after N seconds` wording, so loop detection does not treat a cancellation as a timeout). Partial output captured before the kill is still returned.
- A `SHELL_STOP_POLL_INTERVAL` of `0` restores the old behaviour (run to timeout) for debugging.

**Windows tree kill:** the first `taskkill` pass uses `/F /T` so the `cmd.exe` wrapper's children die with the root. The second pass stays plain `/F`, and WMIC-discovered leaf PIDs are killed individually without `/T` — a leaf can have been reparented, and `/T` there could reach unrelated processes.

**Async shells are unaffected:** they are tracked tasks with `__status` / `__kill` control, so they keep running across a Stop (only `terminate_instance`/`dismiss` calls `kill_all`). This is deliberate: the output stays recoverable.

### 5.6 Auto-Dismiss and Resurrection

Idle agents are automatically removed from the pool to prevent resource accumulation. However, their full history persists on disk, enabling resurrection.

**Auto-Dismiss Conditions (ALL must be true):**

1. Agent is NOT currently executing (not in `active_stack`)
2. Last activity exceeds `idle_timeout_seconds` (default: 1600 seconds / ~27 minutes). System agents (Compressor, Security) use a separate, shorter `system_agent_idle_timeout_seconds` (default 300 seconds / 5 minutes)
3. Agent is NOT the main orchestrator ("Maine")
4. Agent is NOT currently halted (halted agents are intentionally paused)

**What Happens on Auto-Dismiss:**

- Instance removed from `pool.instances` — in-memory working set cleared
- Pending operation backups cleaned up
- UI tab closes in real-time via WebSocket broadcast
- **JSONL log file is preserved** on disk as an audit trail

**Resurrection:**

When the orchestrator calls `call_agent` with a `log_file` parameter pointing to a previously dismissed agent's JSONL log:

1. `LoggerManager.load_session_from_log()` reads the file
2. Applies marker stacking reload algorithm (finds all markers, builds working set)
3. New `AgentInstance` created in pool with restored conversation
4. New task message appended and execution begins

This means auto-dismissal is **non-destructive**. Only the in-memory state is cleared; the full history remains available for restoration.

### 5.7 Approval & Security Flow

Sensitive tool calls (shell commands, file writes, etc.) are gated by an approval step before execution. The flow lives in `agent_cascade/operation_manager/approval.py`. Each pending approval is registered with a unique `request_id`; the user answers with `/yes` or `/no` (or the WebUI approve/reject controls, which send a `type:'approve'`/`type:'reject'` **WebSocket** message handled by `WsMessageHandler` — *not* the `/api/approve`/`/api/reject` REST endpoints, which are a separate, `session_token`-gated path used by programmatic clients).

**AFK auto-reject (server-side):**

When the user is away-from-keyboard (AFK), an approval is auto-rejected **once, at registration** — this replaced the browser's renderApprovals loop, so the rejection is deterministic and race-free. It is **skipped while Auto-Ask Security is active**: in that case the pending approval must reach the Security Advisor, which vets it and auto-applies a YES/NO verdict. Only when no automated review will handle the call (security off) does AFK reject immediately, so the call never waits on an absent user. (This is the AFK *approval* path — distinct from the AFK idle-oversight / `AFK_Admin` loop, §5.10.)

**Telegram approval notification (fire-and-forget):**

When a real human decision is pending, the system pushes a fire-and-forget notification to the Telegram bridge (the phone can reply `/yes` or `/no`). The push is **suppressed** in two cases:

- The AFK auto-reject above already returned (no decision is pending).
- Auto-Ask Security is active (the Security Advisor auto-applies a verdict — no human decision is pending).

Sub-agent approvals **do** push: a sub-agent's approval is still a real user decision. There is no dedup (approvals are unique events), and the `request_id` is embedded in the message body because the bridge's `instance_name` is log-only. A bridge failure never breaks the approval flow (guarded with a `hasattr` check + `try/except`).

**Auto-Ask Security:** when enabled, the Security Advisor vets each pending approval and auto-applies a verdict, so no human prompt is surfaced and no Telegram push is sent. The `/api/auto_security` control endpoint toggles this.

**`--yolo` (fully autonomous):** a deliberately dangerous, opt-in launch flag (`start_api_server.py --yolo` / `api_server.py --yolo`). It is gated on **both** yolo-on **and** Auto-Ask Security OFF: while the Security Advisor is active it is a no-op. When active, every user-bound approval is auto-approved immediately (unconditional YES, logged with tool/agent/request_id) — the AFK auto-reject and the Telegram push/blocking wait are bypassed. A one-time console warning is printed at startup.

**Defense-in-depth hardening (beyond the approval flow):** the tool layer also enforces a
trust-wrap default (untrusted tool output is wrapped and its tools restricted), an SSRF egress
guard (`agent_cascade/utils/ssrf_guard.py`) that fail-closes and re-validates every redirect hop,
a restricted-agent network denial (agents in restricted mode get no network egress), an
untrusted-content tool disable (an agent that ingested untrusted content cannot call network
tools), and reviewer/admin read-only floors (a Reviewer or Admin agent can never drop below the
admin tool floor). These complement the external auth gate in §3.4, which secures the
REST/WebSocket surface itself.

### 5.8 System Notification Queues

Out-of-band notices that must reach the model (but are not part of the conversation the agent authored) ride **per-instance in-memory queues** on `AgentInstance`. They are drained into the *next tool result*, never injected as extra USER/ASSISTANT turns, which keeps the conversation shape stable and avoids re-ordering messages.

| Queue | Drained as | Producer / purpose |
|-------|-----------|--------------------|
| `_tool_warnings` | trailing `[SYSTEM NOTIFICATIONS]` block | Generic advisories: truncation hints, path-security notices, shell safe-mode low-RAM advice, MCP-unload announcements, memory/skill hints, **context-limit warnings** |
| `_cache_notifications` | leading `[CACHE INFO]` block | Model/endpoint cache notices |
| `_pending_notifications` | appended after the notifications block | Compression outcomes (completed / failed / deferred) |

**Producer:** `_queue_tool_warning(pool, instance_name, text)` (`operation_manager/path_security.py`) appends to `_tool_warnings` under the instance's re-entrant `_compression_lock`; an exact-duplicate string already queued is skipped. All queue writes take the same lock so tool threads cannot interleave.

**Consumer:** `CompressionHandler._assemble_tool_result` (called from `_postprocess_tool_result` in `engine/tool_execution.py`) drains and clears the queues while assembling every tool result. Assembly order is `[CACHE INFO]` → (possibly truncated) tool body → `[SYSTEM NOTIFICATIONS]` → pending compression notices → `[TRUNCATED]` footer, so notifications are never lost to body truncation. The assembled string is what reaches the LLM, the conversation, the JSONL log, and the UI stream — i.e. notification content is persisted and reloads with the session (unlike the old inline mutation of the last LLM message).

**Delivery is best-effort by design:** the queues are drained only when a tool result follows. If the agent ends its run (or is terminated) before another tool call, queued notices are dropped. This is the accepted trade-off for never perturbing the conversation turn structure — the memory-hint system relies on the same contract. Notices that must be guaranteed to persist use a normal logged message instead.

**Context-limit warnings:** `_inject_compression_warning` (`engine/compression_exec.py`) queues `[SYSTEM WARNING: Context window at N% capacity (A/B tokens)…]` when usage crosses `compression_warning_threshold`. It uses this queue deliberately: mutating the last LLM message in place was invisible to the log/UI and could be lost on a working-set rebuild, whereas the tool-result drain is persisted and user-visible. A successful compression discards stale banners (`_purge_stale_compression_warnings`, called from `CompressionHandler._finalize_compression` with the post-compression readout): a banner queued in an **earlier** turn is always dropped (its cited count is pre-compression), and a banner queued in the **same** turn is kept only while the post-compression usage is still above `compression_warning_threshold` — once the compression drops usage at/below the threshold the "before forced compression" notice is moot and contradictory (BUG_0549), so it is dropped too; an unknown post-compression count keeps it (the legitimate BUG_0498 pre-compression notice).

### 5.9 Media Auto-Captioning (omni-multimodal)

Lets a text-only endpoint "see" media. When an agent's active endpoint lacks a modality's capability (image/audio/video) and the turn carries uncaptioned media of that modality, the API Router auto-generates a caption via a dedicated **omni (multimodal) caption endpoint** and feeds the caption to the text model, so the media's content is not lost.

**Unified gate — `image_caption_mode`** (no separate persisted key):
- `auto` (default) — caption only when the active endpoint is *not* already capable for that modality.
- `always` — caption every new (uncaptioned) media item.
- `off` — never caption.

**Single source of truth** (`api_router_pkg/router.py`): one omni endpoint per `agent_priorities['caption']` resolves per modality (image→`vision_enabled`, audio→`audio_enabled`, video→`video_enabled`), with a per-modality caption prompt (image→alt-text, audio→verbatim transcription, video→scene/action) and a failure placeholder (`[Image]`/`[Audio]`/`[Video]`). Absent-flag defaults are deliberately asymmetric: image absent = *capable* (legacy), audio/video absent = *not capable* — so a non-omni endpoint never silently claims audio/video vision.

**Gate placement (zero side effects on skip).** The mode / auto-native / no-uncaptioned-media gate in `_caption_media_impl` runs before any caption-endpoint resolution, sticky-slot sync, pre-caption KV guard, or caption-model load. A skipped caption pass therefore performs no model swap and no KV churn (the only place a caption model is loaded is `_caption_media_group`, reached only when captioning will actually run). The deferred `media_gen` VRAM restore in `caption_media`'s `finally` fires independently and only when `media_gen` registered one.

**Phase 1 (shipped, `476e3417` v0.14.24):** per-modality endpoint flags + the `agent_priorities['caption']` list (UI Audio/Video toggles + a "Captioner" role row).

**Phase 2 (shipped — backend `f5d99320` v0.14.26, UI `e14b4706` v0.14.28):** the `qwenvl_oai` adapter emits `input_audio`/`video_url` (MIME-tagged inline base64) when the endpoint is capable, with a text fallback (`[Audio file:…]`/`[Video file:…]`) when it is not; the generic media-attach UI (image/audio/video in the chat input bar) is live. `ContentItem` carries `audio`/`video` fields and the flatten paths (state builder, compression) are aligned. The only open item is empirical omni-model validation.

### 5.10 AFK Idle Oversight (AFK Admin)

When the user is **away-from-keyboard (AFK)** and the supervisor goes idle, AC can put that idle
compute to work instead of sitting still. In **AFK admin mode**, each idle nudge spawns a
session-continuing **`AFK_Admin`** child (`agent_class='Admin'`, `instance_name=AFK_ADMIN_INSTANCE_NAME`
— default `AFK_Admin`, env `AGENT_CASCADE_AFK_ADMIN_INSTANCE_NAME`) that reviews the idle
supervisor's session log + telemetry and hands back a **single follow-up TASK**, which is posted to
the root's user queue and starts a new run (`api_server.py:_afk_admin_nudge` →
`child_runner.run_child_core`).

**Purpose — by design, not a defect.** The Admin walks a priority ladder (polish → recent bugs →
open bug-tracker tickets → perf → cleanup → tech-debt → free research) and dispatches the highest
actionable item, so the fleet keeps making progress while the user is away. The loop has **no
terminal/stop state** ("never declare the window closed") — that is *intentional*: the point is to
*use* the idle time productively, not to stand by. See `[[tier7-afk-oversight-loop-and-escalation-exit]]`
and `.agent_lessons/afk-admin-productive-re-dispatch-is-by-design.md` for the design rationale.

**Cadence & gate.** The idle-nudge gate (`api_server.afk_should_nudge`) fires once per
`AFK_NUDGE_COOLDOWN` (5 min, `AFK_NUDGE_COOLDOWN = 5*60`) while `afk_enabled` is on, the instance is
idle (not generating, state `IDLE`), no work is queued, and the previous nudge's cooldown has
elapsed. An `_afk_admin_in_flight_ts` lease de-bounces stacked dispatches; it self-expires after
`AFK_ADMIN_LEASE_TTL` (10 min) so a force-killed/crashed `_afk_admin_nudge` thread cannot wedge the gate forever.

**Warm instance.** The `AFK_Admin` instance is **reused across dispatches** (`force_fresh=False`,
session-continuing) — its accumulating context is what lets it recall work it already dispatched
(tier-0 dedup) and not re-issue it.

**Task extraction.** The dispatch extracts only the `[TASK]…[END]` block from the Admin's final
message (`child_runner._extract_task_block`), so analysis/prose never reaches the root. If the run
extends into an **auto-skill reflection**, the conversation tail is reflection history, not the
task-bearing message; extraction then uses the pre-reflection task snapshot
(`instance._auto_skill_task_output`) captured at trigger time. Without that, a trailing reflection
silently displaced the assigned `[TASK]` (BUG_0462). When no block is present anywhere, the whole
message is posted verbatim as the task (the Admin skipped the block contract).

**How to enable.** AFK is off by default. It is controlled by three runtime-state keys (single
writer `runtime_state.set_afk`; settable from the WebUI config handlers `afk_enabled` / `afk_message`
/ `afk_mode`, `config_handlers.py`):
- `afk_enabled` (bool, default `False`) — the master AFK toggle.
- `afk_mode` (`'basic'` | `'admin'`, default from `AGENT_CASCADE_AFK_MODE`, else `'basic'`) —
  **`admin`** runs the oversight Admin; **`basic`** just posts the idle nudge text.
- `afk_message` (str, default `''`) — the nudge text (falls back to `AFK_DEFAULT_MESSAGE`).

To enable the AFK Admin: set `afk_enabled=True` **and** `afk_mode='admin'` (WebUI, or
`AGENT_CASCADE_AFK_MODE=admin` for the mode default). This is distinct from the AFK **auto-reject**
of approvals (§5.7), a separate behavior that fires whenever AFK is on.

### 5.11 Grep Search & Scope Filtering

`grep` (`agent_cascade/operation_manager/grep.py`, `GrepMixin.grep`) has one ripgrep fast path
and one pure-Python fallback that must produce the same scope and rendered entries:

- **Fast path / JSON:** `_build_rg_argv` is the single argv builder (shared by line search, the
  zero-match ignore probe, and count-only mode); `--json` events are parsed through
  `_rg_match_fields` / `_iter_rg_json_matches` so line, count, and probe paths cannot drift.
  Zero-match line greps probe with `--no-ignore` to disclose ignored matches, and share one
  `IgnoreResolver` with the over-size diagnostic scan so `git ls-files -z` runs once per repo.
- **Python scope walker:** `_iter_grep_scope_entries` walks with `os.scandir`, prunes ignored
  directories before descending, precompiles include/exclude glob matchers once per grep, and
  takes file sizes from the directory entry when needed (no extra stat per yielded file).
  Diagnostic walks (`_over_cap_rel_paths`, `_scan_large_files`) pass `large_only_bytes` so the
  per-file ignore check runs only for files that survive the size cut.
- **Ignore semantics (`grep_ignore.py`):** `IgnoreResolver` caches parsed ignore specs per
  directory and the active ignore-file chain per parent path; `.gitignore` is repo-gated per
  nearest `.git`, while `.ignore`/`.rgignore` are unconditional and `DEFAULT_IGNORED_DIRS` is
  applied unconditionally in the fallback. `is_ignored_rel` mirrors `is_ignored` without
  constructing `Path` objects for every candidate; tracked-file exemptions (F2) use one
  whole-repo `git ls-files -z` cache keyed by repo root, with `is_git_tracked_rel` resolving the
  repo root/path relation via a relative-path cache. Directory candidates are checked with the
  trailing-slash form only (pathspec's directory rule superset), halving per-directory matching.

Count-only totals, over-cap/partial-coverage notes, timeout flags, and the ignore advisory are
load-bearing output contracts (see the 5-flag `_CountDisclosure` and grep tests) — performance
changes must preserve them byte-for-byte for unaffected paths.

---

## 6. Parallel Instance Separation

Multiple AgentCascade processes can run on the same machine simultaneously without file collisions. Each instance gets its own isolated paths for logs, pool settings, telemetry data, and agent session files.

### Problem Solved

Without instance separation, running two AC processes (e.g., one for development testing and one for production) causes:
- Shared console log → interleaved output that's unreadable
- Shared pool_settings.json → race conditions when either process saves state
- Shared telemetry directories → metrics from different environments mixed together
- Shared agent logs → impossible to distinguish which instance owns which session

### How It Works

Instance ID is configured via:
- **CLI flag:** `--instance-id <name>` (e.g., `python start_api_server.py --instance-id prod`)
- **Environment variable:** `AGENT_CASCADE_INSTANCE_ID=<name>`

The CLI flag takes precedence over the environment variable. When an instance ID is set, paths are modified as follows:

| Path Type | Default (no ID) | With Instance ID "prod" |
|-----------|-----------------|-------------------------|
| Console log | `logs/console_log.log` | `logs/console_log_prod.log` |
| Pool settings | `config/pool_settings.json` | `config/pool_settings_prod.json` |
| Telemetry dir | `logs/telemetry/` | `logs/telemetry_prod/` |
| Agent logs | `logs/orchestrator_main_*.jsonl` | `logs/orchestrator_main_prod_*.jsonl` |

### Example: Running Two Instances

Terminal 1 (development):
```bash
python start_api_server.py --instance-id dev --port 12345
```

Terminal 2 (production):
```bash
python start_api_server.py --instance-id prod --port 12346
```

Each instance now operates independently:
- Console output goes to separate log files
- Pool settings are loaded/saved from separate JSON files
- Telemetry metrics are isolated per environment
- Agent sessions are distinguishable by their log filenames

### Implementation Details

The logic lives in `agent_cascade/instance_id.py`:
- `get_instance_id()` → returns the configured ID or empty string
- `get_instance_aware_path(base_path, instance_id)` → appends `<id>` before file extension or as subdirectory for telemetry

Components using instance-aware paths:
- `log.py` — console logger and agent log filenames
- `agent_pool.py` — pool_settings.json load/save
- `telemetry.py` — telemetry directory creation
- `start_api_server.py` / `start_multi_agent.py` — CLI argument parsing and initialization

### Backward Compatibility

Leaving the instance ID empty (the default) preserves legacy behavior:
- All paths remain unchanged from pre-separation versions
- Existing log files, pool settings, and telemetry data continue to work without migration
- No breaking changes for single-instance deployments

### Per-Run Config & Log Directory Overrides

For multi-tenant or per-run deployments (e.g., one AC instance per game save), three
environment variables relocate the config and log paths so each run is isolated on
disk without touching the shared repo tree:

| Env Var | Relocates | Fallback (when unset) |
|---------|-----------|-----------------------|
| `AGENT_CASCADE_CONFIG_DIR` | the config dir (`media_gen/media_gen.json`, `mcp_servers.json`, `api_endpoints_<id>.json`) | `<project root>/config` |
| `AGENT_CASCADE_LOG_DIR` | the console-log dir (`console_log_<id>.log`) | `<project root>/logs` |
| `AGENT_CASCADE_DEFAULT_WORKSPACE` | the default workspace (session JSONL logs, `pool_settings`) | `workspace/` |

Set all three to a run-scoped tree (e.g. `runs/<id>/`) to fully isolate a run's config
and logs. When unset, behavior is unchanged (fully backward compatible). The config-dir
override is resolved by a single shared helper (`settings.resolve_config_dir()`) so the
media-gen, MCP, and endpoint paths can never drift apart.

---

## 7. Agent Templates & DNA

### What Are Agent Templates?

An agent template is a pre-configured `Assistant` instance that defines everything needed to create a new agent of that type: its system prompt, available tools, maximum turns, and behavioral constraints. Templates are loaded once at pool initialization and reused for every instance of that agent class.

### Template Loading Process

```
Pool Initialization
       │
       ▼
┌──────────────────────┐
│ _discover_agents()   │ ← Scan agents_dir for Python files
└────────┬─────────────┘
         │
         ▼
┌──────────────────────┐
│ agent_factory.py     │ ← Load each agent class from its module
└────────┬─────────────┘
         │
         ▼
┌──────────────────────┐
│ Create template      │ ← Instantiate with LLM config, workspace paths
│ pool.templates[name] │   Register in template registry
└──────────────────────┘
```

### Defining an Agent Class

Each agent type is implemented as a Python class that extends `Assistant` (which itself extends the base `FnCallAgent`). The class defines:

- **System Prompt:** Instructions, behavioral guidelines, and contextual information
- **Tool Map:** Available tools and their argument schemas
- **Function Handlers:** Methods that execute each tool call

### Built-In Agent Types

| Agent Class | Role | Key Tools | Notes |
|-------------|------|-----------|-------|
| `Orchestrator` | Session coordinator, task delegation | `call_agent`, `dismiss_agent`, `compress_context` | The root agent; manages overall workflow and delegates to specialists |
| `coder` | Code generation and modification | File read/write, shell commands, code analysis | Handles implementation tasks assigned by the orchestrator |
| `researcher` | Information gathering and analysis | Web search, document parsing, URL extraction | Gathers external data the orchestrator needs for decision-making |
| `SecurityAdvisor` | Tool call approval/rejection | Security analysis prompt | Special-purpose agent invoked automatically for sensitive operations |

### Template Composition

```
┌─────────────────────────────┐
│       FnCallAgent (base)    │  ← _call_llm, _call_tool, tool detection
└──────────────┬──────────────┘
               │ extends
               ▼
┌─────────────────────────────┐
│      Assistant              │  ← + RAG capabilities, knowledge prep
└──────────────┬──────────────┘
               │ extends
               ▼
┌─────────────────────────────┐
│      Orchestrator           │  ← System prompt + call_agent/dismiss_agent
└─────────────────────────────┘

┌─────────────────────────────┐
│      Orchestrator           │  ← Same base, different tools/config
│        (as "coder")         │  ← File tools, shell commands
└─────────────────────────────┘
```

Every agent class follows the same pattern: extend `Assistant`, define a system prompt and tool map, register in the factory. There is no special inheritance for the orchestrator — it uses the exact same base classes and execution engine as every other agent.

### Building Messages from Templates

When a new agent instance is created (either as the root session or via `call_agent`), the ExecutionEngine builds its initial conversation from the template:

1. **System Message:** Built by `_build_system_message(template, instance_name, caller)` — includes the template's system prompt plus session metadata
2. **Task Message:** Built by `_build_task_message(args, caller)` — contains the actual work assignment passed via `call_agent` arguments

These two messages form the foundation of every agent's conversation history.

#### Canonical System Prompt Assembly

`conversation[0]` is assembled from one soul base plus a fixed set of injected
markdown sections. `agent_cascade/engine/system_prompt.py` is the single source of
truth for the section vocabulary, the locate/insert/replace primitives and the
composition order — every creation and refresh path routes through it:

```
You are <instance>.            ← identity line (soul base)
<soul body ...>                ← template soul text
## Session Metadata            ← supervisor / system / working dir / extra paths
## AVAILABLE AGENTS            ← agent-class registry + advanced-feature notes
## Active Skills               ← full skill bodies (e.g. self-augmentation)
## Trust Boundary              ← present only when the untrusted-output wrapper is ON
```

- **Section boundaries are top-level `## ` headings.** A `###` sub-heading inside a
  section body (the registry's `### Advanced Feature`, or any heading inside a skill
  body) is part of the section — it does not terminate it.
- **`upsert_section` inserts or replaces.** The historical replace-only primitive
  could never restore a section that had been wiped (the Session Metadata loss in
  BUG_0530). Upsert is byte-identical when the logical content is unchanged, preserving
  the KV-cache prefix.
- **Session Metadata is anchored after the identity line** (via
  `insert_after_identity`); the other sections follow the soul body in the order above.
- **The `_saved_work_folders` snapshot pins a session's extra paths.** Restored sessions
  restore it from the log; a soul refresh re-stashes it from the prompt's own metadata
  so the next per-turn rebuild reproduces the same path list instead of narrowing to the
  live `OperationManager`.

**Single builder — `build_instance_system_prompt`.** `engine/system_prompt.py` exposes
`build_instance_system_prompt(pool, instance)` as the one live-source builder of
`conversation[0]`. Every path that writes the system prompt — fresh root/job creation,
child spawn, soul refresh, per-turn refresh and chapter rotation — calls it, so a freshly
created instance's `conv[0]` is byte-identical to a refreshed one. Each section is re-derived
live from its owner: the soul base (honouring a bespoke `_bespoke_base_override`), Session
Metadata, the AVAILABLE AGENTS registry, Active Skills (bodies re-fetched through the skill
manager, deleted skills skipped, `self-augmentation` promoted before the count cap), and the
Trust Boundary gated on the resolved untrusted-output wrapper flag. Keeping `compose_system_prompt`
as its internal assembler means section vocabulary, order and primitives stay a single source.

**Soul refresh.** `_apply_soul_refresh_to_existing_instances` (called on every
`refresh_agents()`) rebuilds `conversation[0]` through that same builder against the fresh
soul base instead of verbatim-copying the old sections. A base-portion change therefore
propagates to every existing instance, while skill bodies, the agent registry and the trust
flag come from their live owners (not the stale prompt). `_saved_work_folders` is re-stashed
from the prompt's own metadata so narrowed `OperationManager` folders never clobber session
paths. The rewrite unfreezes the prompt and bumps the config version so volatile sections
refresh with live data on the next turn.

---

## 8. WebUI Architecture

### Overview

The WebUI provides a real-time interface for interacting with Agent Cascade. It connects to the system via WebSocket and receives state updates that it renders as interactive chat tabs.

### Data Model on the Frontend

The backend sends a flat dictionary of instances with parent pointers:

```json
{
  "instances": {
    "Maine": {
      "instance_name": "Maine",
      "agent_class": "Orchestrator",
      "messages": [...],
      "active": true,
      "agent_state": "RUNNING",
      "is_halted": false,
      "parent_instance": null,
      "has_queued_messages": false,
      "is_waiting": false
    },
    "Coder1": {
      "instance_name": "Coder1",
      "agent_class": "coder",
      "messages": [...],
      "active": false,
      "agent_state": "IDLE",
      "is_halted": false,
      "parent_instance": "Maine",
      "has_queued_messages": true,
      "is_waiting": false
    }
  },
  "active_stack": ["Maine"],
  "session_name": "Maine",
  "stopped": false
}
```

### Tab Rendering

The frontend builds a tree from the flat instance list:

```javascript
// Step 1: Create nodes for all instances
nodes = { "Maine": {...}, "Coder1": {...} }

// Step 2: Link children to parents
// Coder1.parent_instance = "Maine" → Maine.children.push("Coder1")

// Step 3: Calculate depth via BFS
// Maine.depth = 0 (root)
// Coder1.depth = 1 (child of root)

// Step 4: Render tabs
// Depth 0 → main chat tab
// Depth 1+ → sub-agent tabs (possibly nested/indented)
```

### UI Indicators

| State | Visual Indicator |
|-------|-----------------|
| `active: true` | Pulsing/glowing tab indicator (agent is RUNNING) |
| `agent_state: "RUNNING"` | Real-time state name displayed in tooltip or status bar |
| `is_halted: true` | Pause icon on tab |
| `has_queued_messages: true` | Message bubble indicator |
| `is_waiting: true` | Spinner or "waiting" badge (blocked on API slot) |
| Instance dismissed | Tab closes automatically via WebSocket event |

### No Structural Duality in the UI

The frontend treats all instances uniformly. There is no special rendering logic for "main" vs. "sub" agents. Each instance gets a tab, and the tab structure is derived entirely from the `parent_instance` field. This eliminates the need for separate code paths for root agent tabs and sub-agent tabs.

### WebSocket Protocol

The API server broadcasts two types of messages:

| Message Type | Use Case | Content |
|-------------|----------|---------|
| `state` (full snapshot) | Initial connection, periodic updates | Full serialized state from `build_state()` |
| `stream_update` (delta) | During active LLM generation | Lightweight response delta + instance status from `build_stream_update()` |
| `stacks_result` | Stack/session operations | Response to `stacks_list`/`stacks_swap`/`stacks_snapshot`/`stacks_new`/`stacks_delete` (status + active stack id / removed ids); a `warning` frame is sent when `ENABLE_STACK_SWAP` is off |

Clients handle these transparently — full snapshots replace the current view entirely, while stream updates merge deltas into the active response.

**Partial vs. non-partial frames.** `is_partial=True` tells the client to merge messages in place (with a `history_count` stale guard); `is_partial=False` wholesale-replaces the agent state. A frame with no live streaming responses is non-partial. During active streaming, the periodic `force_full` recovery frame sends full history (`startIdx=0`) but stays `is_partial=True` so it does not force a wholesale object replacement every interval; only an actual conversation shrink (`prefix_shrank`, e.g. compression trimming history) sets `force_non_partial=True` so the trimmed history is not dropped by the stale guard.

**Queue-purge recovery.** When the global WS send queue is full, `_put_stream_update` purges queued `stream_update` deltas while preserving structural events, then clears the `force_full` timers for affected instances so the next frame is an authoritative snapshot. Affected instances are extracted from the frame's `agent_instances` keys (the real wire shape) as well as the legacy top-level `instance` field.

### Sessions Panel & Stack Controls

When `ENABLE_STACK_SWAP` is on, the Settings sidebar and Sessions area render from the
`GET /api/stacks` / `stacks_result` payloads:

| Control (DOM id) | Element | Wire |
|---|---|---|
| `#sessionsList` | Newest-first saved-session list (caption / trigger / time per row) | rendered from `details` |
| `#activeSessionCard` | Active-session card + **Save now** | `stacks_snapshot` |
| `#new-session-modal` | New Session name dialog (empty → `Maine`) | sends `stacks_new` |
| `#import-modal` | Import window (session list **or** a typed full path — `#importPathInput`; `replace`/`add`/`new_stack`) | `POST /api/session/restore` / WS `load_session` |
| `#setting-enable-stack-swap`, `#setting-stack-restore-on-boot` | Settings toggles | `POOL_SETTINGS_MAP` entries → `saveSettings`; hydrated from the `pool_settings` snapshot each frame |

Row **Open** sends `stacks_swap` (`{target_stack_id[, target_snapshot_id]}`); row **Delete** sends
`stacks_delete`; the panel and toggles only appear once `stacks_result.details.enabled` is true, so a
gate-off server shows a disabled hint instead.

### Source Style & Guards

`web_ui/*.js` (the browser bundle) and `tests/*.js` (the node regression harnesses that
extract fragments of it) are **space-indented with 2 spaces** — a single style per file,
because a tab-indented region makes the indent unit ambiguous at any edit site: a
line-only insertion can then re-base a neighbouring block's leading whitespace and land
whitespace-only `+`/`-` pairs in an otherwise additive diff. That ambiguity is invisible
to `node --check` / `syntax_check` (JS parses identically regardless of leading whitespace).

| Layer | File | Role |
|-------|------|------|
| Editor hint | `.editorconfig` | `indent_style = space`, 2 for `web_ui/*.js` + `tests/*.js` (4 for `*.py`) |
| Pre-commit | `scripts/check_js_indentation.py` | Fails the commit on any tab-indented line |
| Test (CI) | `tests/test_js_indentation.py` | Same analyzer applied to every guarded `*.js` |

Both entry points import the shared analyzer `tests/_js_indent_check.py`, so the rule has a
single implementation.

---

## 9. Memory-Hint System

The **memory-hint** feature proactively reminds an agent to re-read relevant project memories (`.agent_lessons/*.md` lessons) — and, optionally, to load relevant skills — when a turn's text strongly matches them. It is a **best-effort, non-critical** subsystem: everything runs off the main execution loop on a background daemon worker, every failure is swallowed, and a hint can never alter the agent's behavior except by surfacing a short advisory note.

> Design source: `plans/memory_hint_PLAN.md` (original feature) and
> `plans/skills_in_memory_hints_PLAN.md` (skill-suggestion extension). This section documents the implemented system as it stands.

### 9.1 What It Does

- **Memory hints:** When a turn's assistant text/reasoning strongly matches one or more lessons the agent has *not* recently read, a hint is queued telling the agent to re-read those specific lesson files (shown as absolute paths).
- **Skill suggestions:** On the same delivery path, relevant skills that are *not* already loaded may be suggested so the agent can pick up expertise it hasn't activated yet.

The hint rides the existing **tool-warning queue** (`_queue_tool_warning` → `_tool_warnings`) and is drained into the next tool result. There is **no USER-message injection**: if no tool result ever follows, the hint is simply dropped. This keeps KV-cache prefixes stable and avoids perturbing the conversation.

### 9.2 Architecture Overview

```
Turn loop (engine/core.py)
   │  _maybe_submit_memory_hint() — Phase-3/4 boundary, any turn with text/reasoning
   │  (tool-only turns & SLEEPING instances skipped; query = first N chars of text+reasoning)
   ▼
MemoryHintManager.submit()          [non-blocking, most-recent-wins per instance]
   │  job dict → queue.Queue  (stale duplicates filtered by generation counter)
   ▼
Daemon worker thread (_run / _process_job)     [background; never blocks main loop]
   │
   ├── Memory sub-pipeline  _match_memories()      TF-IDF cosine + self-calibrating gate
   └── Skill  sub-pipeline  _match_skills_for_hint() keyword-fraction floor (INDEPENDENT)
   ▼
_build_combined() → ONE hint string (memory block + optional skill block)
   ▼
_deliver() → _queue_tool_warning(pool, instance, text)   [drained into next tool result]
```

**Key architectural constraint:** the memory matcher scores on **TF-IDF cosine similarity** while the skill matcher scores on **keyword-fraction (0..1)**. These are different scales and are *never* mixed into the same floor/gap arithmetic. Each sub-pipeline has its own independent gate; they are merged only at the text-building stage.

### 9.3 Module Layout (`agent_cascade/memory_hint/`)

| File | Responsibility |
|------|----------------|
| `manager.py` | `MemoryHintManager` — daemon worker, job queue, vault-index orchestration, both sub-pipelines, hint building & delivery, read-tracking callback. Owns the gate constants. |
| `matcher.py` | `MemoryMatcher` — stdlib TF-IDF + cosine similarity over a merged per-vault lesson index (identity field weighted 3×). |
| `vault.py` | Vault discovery (`.agent_lessons/` under base_dir + extra RO/RW folders), best-effort frontmatter parsing, and `VaultIndex` (per-vault mtime-cached rebuild). |
| `stats.py` | `memory_stats.json` sidecar — per-lesson read counts, atomic (`os.replace`) best-effort diagnostics. |
| `__init__.py` | Public exports (manager, matcher, vault helpers, stats, gate constants). |

**Wiring points outside the package:**

| Location | Role |
|----------|------|
| `pool/core.py` (~L240) | Creates `MemoryHintManager(pool)`; starts the worker + initial `rescan_vaults()` only when `memory_hint_enabled`. Always created so a runtime UI toggle takes effect without restart. |
| `engine/core.py` `_maybe_submit_memory_hint` / `_extract_memory_hint_query` | Per-turn submit hook at the Phase-3/4 boundary; builds the query from assistant text + reasoning only (never tool calls). |
| `tools/custom/file_ops.py` `_track_memory_read` | ReadFile hook: when a lesson under a vault is read, calls `on_memory_read` to record it in `_memories_read` and bump stats. |
| `operation_manager/__init__.py` (~L127) | Triggers a vault rescan on work-folder change (`set_extra_work_folders`). |

### 9.4 The Memory Gate (Self-Calibrating Specificity Check)

The memory gate is **not** a fixed threshold; it is a self-calibrating *specificity* check designed to fire only on a single clear winner and stay silent on diffuse/generic turns:

1. **Signal floor** — `top1 < floor` → skip (no real signal). The `floor` is an EWMA of per-turn top-1 scores, bounded below by `FLOOR_MIN`.
2. **Specificity gap** — `top1 − top2 < GAP` → skip (a diffuse tie / multi-topic query).
3. **Noise gate** — more than `MAX_HINTS_PER_TURN` docs at/above the floor → skip (query too generic).

The EWMA floor is fed on *every* matched job (fire or skip) so it tracks the corpus's own score distribution; it is in-memory only (a fresh process re-seeds and re-calibrates). The `memory_hint_threshold` setting is an **optional override that can only RAISE the floor** (make hints rarer), never lower it — `0` = pure adaptive behavior.

| Constant | Value | Meaning |
|----------|-------|---------|
| `GAP` | 0.03 | Minimum top1−top2 separation for a single clear winner |
| `FLOOR_SEED` | 0.20 | Initial adaptive floor before any turns are seen |
| `FLOOR_MIN` | 0.12 | Hard lower bound on the EWMA floor |
| `EWMA_ALPHA` | 0.05 | Per-turn learning rate for the adaptive floor |
| `MAX_HINTS_PER_TURN` | 4 | More than this many strong matches → treated as noise, skip |

These were **tuned empirically** from a labeled replay of real agent queries through the actual matcher (see `plans/memory_hint_TUNING.md`) — not derived from first principles. Re-tune if the vault or query mix shifts materially.

### 9.5 The Skill Gate (Independent)

The skill sub-pipeline uses a **three-gate adaptive system** (BUG_0041 fix) over `SkillManager.match_skills_with_stats`. It is completely independent of the memory cosine floor — separate EWMA state, separate lock, separate constants. It has *no* specificity-gap requirement, because suggesting 2–3 relevant skills on a diffuse query is legitimate.

**Gate 0 — Absolute junk guard:** `top1 < SKILL_JUNK_MIN` (0.0375) → skip. Non-adaptive; bounds the worst case regardless of EWMA state.

**Gate 1 — Adaptive EWMA floor:** The floor is an EWMA of per-turn *length-corrected* top-1 scores (`top1 × n_in_vocab / max(n_in_vocab, SKILL_REF_TOKENS)`), seeded at `SKILL_FLOOR_SEED` (0.055) and bounded below by `SKILL_FLOOR_MIN` (0.035). The `memory_hint_skill_threshold` setting is a **raise-only override** (clamped to [0, 1.0]); `0` = pure adaptive behavior.

**Gate 2 — Relative noise gate (post-dedup):** After cooldown/loaded dedup, if more than `max(SKILL_HINT_MAX_ENTRIES, int(len(matches) × SKILL_HINT_NOISE_RATIO))` skills survive → skip as generic. Evaluated on the post-dedup list so already-loaded/cooldown skills don't suppress a valid hint.

- **Cap:** `SKILL_HINT_MAX_ENTRIES` = `settings.MAX_AUTO_SKILLS_PER_CALL` (3), applied after dedup/cooldown in score-descending order.
- **Dedup:** skips skills already in the instance's `_loaded_skill_names` (read under `_compression_lock`).
- **Cooldown:** per-instance `_recently_skill_hinted` map, applied with `max(memory_hint_cooldown_seconds, SKILL_HINT_ENTRY_COOLDOWN_SECONDS)` where `SKILL_HINT_ENTRY_COOLDOWN_SECONDS` = 1800 (30 min). The dedicated floor prevents a low memory-re-read cooldown (the BUG_0233 session had 5 s) from turning skill suggestions into per-turn spam; a longer memory cooldown still applies.

> **Note:** `SKILL_HINT_MIN_SCORE` (= 0.15) is retained as a nominal AUTO-mode score for backwards compatibility and as the junk-guard reference (`SKILL_JUNK_MIN = SKILL_HINT_MIN_SCORE × 0.25`). It is **not** the hint gate anymore.

### 9.6 Dedup, Cooldown & Per-Instance State

All state is stored on `AgentInstance`, mutated under `_compression_lock`, and reset together by `_reset_memory_hint_state()` (on L1/L2 compression and session reset):

| Field | Type | Purpose |
|-------|------|---------|
| `_memories_read` | `set` | Vault-relative lesson paths already read this session — never re-hint these. |
| `_recently_hinted` | `dict` | Lesson path → last-hint monotonic ts (memory cooldown guard). |
| `_last_memory_hint_turn` | `int` | Last turn a memory hint fired (diagnostics). |
| `_recently_skill_hinted` | `dict` | Skill name → last-hint monotonic ts (skill cooldown guard). |
| `_last_skill_hint_turn` | `int` | Last turn a skill hint fired (diagnostics). |

Cooldown entries older than the window are pruned on each match, bounding dict growth. Cooldowns are recorded **before** delivery (only for what is actually delivered) so a fast re-match is throttled.

### 9.7 Hint Text Format

Deterministic ordering: memory entries (score-desc) first, then skills (score-desc). Memory-only output is **byte-identical** to the legacy format (regression-guarded by tests). The `[MEMORY HINT]` umbrella tag always leads so log/UI filtering keyed on that tag catches every variant.

```
[MEMORY HINT] Relevant memories you may want to re-read (2):
  - N:\work\WD\AgentWorkspace\.agent_lessons\compression-debug.md
  - N:\work\WD\AgentWorkspace\.agent_lessons\lock-ordering.md
Skills you may want to load (2):
  - docker-best-practices
  - pytest-docker-subprocess-hang
```

Memory paths are clipped to `HINT_ENTRY_MAX_CHARS` (256, sized so absolute Windows vault paths survive); skill names are short and not clipped. A skill-only hint reads `[MEMORY HINT] Skills you may want to load (N):`.

### 9.8 Concurrency & Failure Isolation

- **Non-blocking submit:** `submit()` is a non-blocking queue put of a small dict; the main loop never waits.
- **Most-recent-wins:** a per-instance generation counter means only the newest pending job per instance is processed; stale duplicates in the transport queue are filtered by generation on pop.
- **TTL drop:** jobs older than `JOB_TTL_SECONDS` (30 s) are dropped so an agent is never hinted about a turn it has long since passed.
- **Failure isolation:** each sub-pipeline is independently guarded (`try/except → []`, plus an `isinstance(matches, list)` guard for `MagicMock` test pools). A skill failure can never break the memory path or vice versa; any exception anywhere in the hint path is swallowed (best-effort, logged at debug).
- **Locking:** the memory `_index_lock` and the skill manager's internal lock are **never nested**, so there is no lock-ordering hazard. Cooldown/read-state updates happen under a single `inst._compression_lock` block so memory + skill state are never partially updated.

### 9.9 Vault Discovery & Rescan

A "vault" is a `.agent_lessons/` directory directly under one of the working directories (base_dir ∪ extra RO/RW). Vaults are discovered at startup and rescanned:
- on **work-folder change** (`set_extra_work_folders` callback), and
- as a **safety net** each idle worker tick when `pool._config_version` advances.

Each vault keeps an mtime map so `rescan()` rebuilds only changed files and drops deleted ones; the merged index is keyed by bare vault-relative path (first-vault-wins on cross-vault filename collisions). Alongside the merged index and hub map, each rescan also rebuilds a `rel → vault root` map under the same lock, recording which vault each lesson was indexed from. Hint display paths and stats-sidecar routing consult that recorded map first, so a hinted path always carries the vault root the matcher actually scored — even if the file has since moved or been deleted (the path is then stale-but-correct-root, never session-relative). The first-hit-wins `is_file()` walk over a root snapshot captured under the same lock remains only as a last-resort fallback for rels the map does not know, keeping "first vault wins" consistent between scoring and display.

### 9.10 Settings

| Setting | Default | Description |
|---------|---------|-------------|
| `memory_hint_enabled` | `False` | Master on/off switch for the whole feature (off by default). |
| `memory_hint_threshold` | `0.0` | Optional floor override — can only RAISE the adaptive floor (make hints rarer). `0` = pure adaptive behavior. |
| `memory_hint_max_entries` | `3` | Max memory entries listed per hint. |
| `memory_hint_query_chars` | `1000` | How many leading chars of a turn's text/reasoning form the query. |
| `memory_hint_cooldown_seconds` | `600` | Cooldown before the same memory may be re-hinted to an instance. Skill entries additionally enforce `SKILL_HINT_ENTRY_COOLDOWN_SECONDS` (1800 = 30 min) so a low memory cooldown cannot make skill hints repeat per-turn (BUG_0233). |
| `memory_hint_skill_suggestions` | `True` | Sub-toggle under `memory_hint_enabled`: independently enable/disable skill suggestions within hints. (Config-only in v1; no dedicated UI checkbox.) |
| `memory_hint_skill_threshold` | `0.0` | Raise-only override floor for the skill sub-pipeline (BUG_0041). Clamped to [0, 1.0]. `0` = pure adaptive behavior. Deliberately separate from `memory_hint_threshold` (different score measure). |

The gate internals (`GAP`, `FLOOR_*`, `EWMA_ALPHA`, `MAX_HINTS_PER_TURN`, `SKILL_HINT_MIN_SCORE`, `SKILL_HINT_MAX_ENTRIES`) are **module constants**, not user settings — matching the design philosophy of exposing only high-level knobs. Settings are read live each cycle from `pool.llm_cfg` with defensive fallbacks so a bad persisted value can never crash the worker.

### 9.11 Testing

- **Unit:** `tests/memory_hint/test_memory_hint.py` (gate behavior, both sub-pipelines, dedup/cooldown, byte-identical memory-only regression guard, failure isolation, toggle-off).
- **E2E:** `tests/memory_hint/test_memory_hint_e2e.py` (submit → worker → tool-warning drain path).

Run the full `tests/memory_hint/` suite serially (per lesson `pytest-docker-subprocess-hang`, host `shell_cmd` is reliable for pytest; avoid code_interpreter subprocesses).

---

## 10. Skill System

The **Skill System** is the lifecycle manager for reusable, cross-project *procedures* ("how to do X"). A skill is discovered on demand, optionally auto-loaded into an agent's context, evolved by agents via proposals, and — critically — **automatically invalidated and rebalanced**: skills that prove useless, bad, or stale are auto-retired to `INACTIVE` without any manual cleanup.

> **Why this section matters:** the skill system already owns skill lifecycle and invalidation. A reader checking whether "skills need a load/usage gate" or "we need to suppress useless skills somewhere" should see that this is handled here — in the durable-metrics scoring + rebalance pass — and NOT somewhere ad-hoc (e.g. in the hint pipeline). The hint gate only *suggests*; **invalidation lives entirely in this section's rebalance pass.**

The hint pipeline (§9) *suggests* skills but never decides which remain eligible to be suggested — that is this section. §9.5 explains *how* a skill is suggested; this section explains *whether a skill still exists to be suggested at all*.

Module map: `agent_cascade/skills/` (manager, scoring, matcher, advisor, parser) + `agent_cascade/memory_hint/manager.py` (auto-load + the precision re-rank) + knobs in `agent_cascade/settings.py`.

### 10.1 What a Skill Is

A skill is a single **`SKILL.md`** file: YAML frontmatter (`name`, `description`, `version`, `triggers`) followed by a markdown body of the procedure. The frontmatter `description`/`triggers` are what scoring and `scan_skills` match against; the body is the expertise injected into context.

- **Location:** discovered from `agents/global/skills/` (the global root), with per-agent (`agents/*/skills/`) and user (`workspace/skills/`) roots that override on name collision; a pending upgrade candidate under `agents/global/candidates/` is *strictly highest* priority while it exists (`skills/manager.py:72-79`).
- **Skill vs memory:** a skill is a **cross-project procedure** ("how to do X"); a `.agent_lessons/*.md` memory is a **project-specific fact** ("what happened with Y"). They live in separate trees and are surfaced by separate subsystems (this section vs §9's memory path).

### 10.2 Discovery & Loading

| Mechanism | Entry point | What it does |
|-----------|-------------|--------------|
| **Discover/rank** | `scan_skills` tool (`tools/custom/scan_skills.py:32`) | Relevance-scored listing of registered skills for a query; `preview="<name>"` returns a skill's raw text. Read-only. |
| **Explicit load** | `load_skill` tool (`tools/custom/load_skill.py:21`) | Injects the selected skills' full instructions into the *calling* agent's context this turn. |
| **Auto-load (count)** | `_maybe_autoload_skills` (`memory_hint/manager.py:613`) | If a skill has been *hinted* `memory_hint_skill_autoload_threshold` times (default **3**) and was never loaded, it is auto-injected via the same `inject_skill` path an explicit `load_skill` uses (BUG_0263). Best-effort; never breaks the hint path. |

Auto-load is gated by `skill_autoload_enabled` (ON by default) and read live from the pool config each cycle (`memory_hint/manager.py:380-394`).

### 10.3 Evolution (`propose_skill`)

`propose_skill` (`tools/custom/propose_skill.py:338`) creates a new skill **or** updates an existing one. There is no manual review step — a rating-based decision gate finalizes both paths:

- **New skill** — created **unrated** (no usage/ratings yet) and served immediately. Once validated it is auto-promoted into `agents/global/skills/` (`AUTO_SKILL_AUTO_PROMOTE=True`, `settings.py:920`). Being unrated means scoring treats it as neutral quality (`q̂ = q0` at `n=0`) and it enters the PROTECTED/fair-window so a brand-new skill is never instantly evicted.
- **Update** — written as a **live-serving candidate** under `agents/global/candidates/<name>/SKILL.md`. A candidate always wins the serving race while it exists, so the new version serves right away (`_PRIORITY_CANDIDATE=4`, `manager.py:74-79`). It is later **promoted** or **discarded** by `evaluate_candidates` (the rating-based decision gate, `manager.py:2496`): once the candidate accumulates `CANDIDATE_MIN_RATINGS` (5) ratings it is compared to the incumbent (2-decimal averages) — candidate ≥ incumbent → promote, else the incumbent is restored. A candidate short of the bar after `CANDIDATE_MAX_PENDING_DAYS` (14) is promoted anyway (it has been serving since registration, so the swap is a no-op; prevents a hanging unrated candidate). Triggered on startup, at each registration, and on a 30 s safety timer.

### 10.4 Invalidation & Rebalance (the lifecycle gate — the key behavior)

`rebalance_active_skills` is a one-shot pass that classifies every active skill and evicts the losers. It runs in a background thread at startup (`pool/core.py`), gated by the master switch `skill_auto_invalidate_enabled` (ON by default). It never raises — a failure logs and can never break startup.

**Scoring** (`skills/scoring.py`, pure — no I/O). Each skill's score is a bounded product of usage, quality, load-waste, and recency factors:

`score = u(n) · [ q̂(n,avg) / 10 ] · w(L,n) · r(A)`

where `u` = saturating usage (`n`=loads), `q̂` = shrinkage quality vs the neutral baseline `q0=5.0`, `w` = load-waste penalty (`L` loads vs `n` actually used — penalizes skills loaded but never used), and `r` = bounded activity-recency tiebreaker over `A` = user-turns since the skill last had a chance to be used.

**Classification** (`skill_classify`, `scoring.py:59`; precedence BAD > PROTECTED > {USEFUL, USELESS} > UNPROVEN, keyed off `q̂`, `n`, and `A` — *not* the raw score). Defaults: `q0=5.0`, `δq=0.5`, `n_min=5`, `fair_window_turns=50`.

| Class | Trigger | Eviction behavior |
|-------|---------|-------------------|
| **BAD** | `q̂ ≤ q0−δq` **and** `n ≥ n_min` (demonstrably harmful, confident) | Evicted by the absolute gate **even if young** |
| **PROTECTED** | `A < fair_window` (~50 turns) unless BAD | **Immune** to both gates while the fair window is open (a new/just-used skill can't be instantly retired) |
| **USEFUL** | `q̂ ≥ q0+δq` **and** `n ≥ n_min` | Kept; lowest eviction priority |
| **USELESS** | `|q̂−q0| ≤ δq` (neutral quality, not earning its keep) | Evicted by the absolute gate **once past the fair window** (while young it is PROTECTED) |
| **UNPROVEN** | otherwise (below/above baseline but `n < n_min`) | Monitor / keep (exploration) — only cap-eligible |

**Eviction is OR-composed** (`rebalance_active_skills`): a skill is removed if **either** the absolute gate catches it (`_ABSOLUTE_GATE_CLASSES = {BAD, USELESS}`) **or** the count-cap budget selects it. PROTECTED skills are excluded from the candidate set entirely. The eviction set is ordered by `eviction_rank_key` (`scoring.py`) so `BAD < USELESS < UNPROVEN < USEFUL` evicts first, and bounded by `max_evictions_per_pass` so a bad config can't nuke the corpus.

The count target is now **value-driven** (BUG_0314, decision OD-4=a): `raw = round(K × n_valuable)`, where `n_valuable` is the count of **SERVE-CANDIDATE** skills (active ∪ servable, non-env-disabled inactive) whose class is in `manager._VALUE_CLASSES = {PROTECTED, USEFUL}`. UNPROVEN is **no longer counted as valuable for the cap** (it still sits outside the absolute eviction *gate* as exploration — only the cap retired it). Counting over the union means deactivating a skill can't ratchet the target down (Q4, no-ratchet). The eviction budget then retires the **NON-valuable actives** bounded by `[min_cap, max_cap]` (composition fix, §3b/OD-6), so a pass never leaves junk occupying slots while valuable inactive skills go orphaned. `min_cap`/`max_cap` are a **hard floor/ceiling on eviction**, never a force-enable mandate; `SKILL_ACTIVE_TARGET_K=1.0` (`settings.py:906`) is an optional multiplier retained for continuity (OD-2). `n_qualified` (the old touched count) is still reported for the UI table but no longer drives the cap.

**An evicted skill is set `status='inactive'`** and added to `_disabled_names`, then dropped from the discovery cache + registry → it is **no longer servable and no longer hintable**. Re-enable is the other half of the pass: it raises the active count back toward `raw` but **only refills with VALUABLE inactive skills** (OD-6), so a pass never re-enables the low-value skills it just evicted. A re-enable therefore only happens for a skill that has become VALUABLE again — rated `USEFUL`, or back inside a fresh `PROTECTED` window. An **unrated** skill never returns: once inactive its activity clock keeps aging, so it cannot regain `PROTECTED` and never enters `_VALUE_CLASSES` (OD-5). Ratings refresh that clock; loads do **not**. This makes the pool's steady state `min_cap` + the rated core. For the UI, `evict_threshold = max(min_cap, min(max_cap, raw))` is the **nominal** clamp of `raw` shown on the threshold card, while `summary['target']` is the **actual** post-pass active count; `compute_rebalance_preview` mirrors the pass read-only.

> **The value bar is the de-facto pool-size knob.** Tuning the value bar (`n_min` / `δq` / `fair_window_turns`, module constants in `skills/scoring.py`) is what sizes the pool: lowering it makes fewer skills VALUABLE → a smaller pool; raising it grows the pool. `SKILL_ACTIVE_MIN_CAP` / `SKILL_ACTIVE_MAX_CAP` are **hard eviction floor/ceiling only** — they constrain what can be evicted, not how large the pool is.

**`prune_stale_metrics`** (`manager.py:351`) then removes the metrics entry for skills that leave the live set entirely (file gone everywhere). Disabled, platform-incompatible, `INACTIVE/`-subfolder, and candidate skills are **kept** (their on-disk artifact still exists). A scan error on an existing root aborts the prune — a partial scan never triggers deletion.

### 10.5 Durable Metrics Store (`agents/global/skills-metrics.json`)

A **durable, cross-restart per-skill clock** — not a per-session counter (`manager.py:258`, schema 1.3, `_default_metrics_entry` at `manager.py:135`). This persistence is what makes invalidation correct: usage/recency survives restarts and session boundaries, so a skill loaded once across many sessions isn't mistaken for fresh.

| Field | Meaning |
|-------|---------|
| `total_loads` | Cumulative loads (drives the usage + load-waste factors) |
| `hints` | Cumulative hint credits (feeds the precision re-rank, §10.6) |
| `status` | `active` \| `inactive` — the live eligibility flag |
| `last_activity_turn` | Global-turn value at the skill's last activity (for the recency age `A`) |
| `by_version` | Per-version rating history (avg rating + `last_used`), schema 1.2 |
| *(top-level)* `global_activity_turns` | Cumulative user-turn clock bumped once per user turn; drives `A` for every skill |

**Store path and write safety.** The path is `AGENT_CASCADE_SKILLS_METRICS_FILE` (env) or the CWD-relative default `agents/global/skills-metrics.json`; empty/unset = default (`_DEFAULT_METRICS_FILE`, `manager.py:85`). Every flush writes a **uniquely named** sibling temp (`_tmp_sibling`, `manager.py:95`: `<name>.<pid>.<rand>.tmp`) and `os.replace`s it over the target, so the server, a CLI and a test process can flush the same store concurrently without consuming each other's temp file. Because the default is CWD-relative and `AgentPool` builds a `SkillManager` on construction, tests redirect the path to a per-test temp file (autouse `_isolate_skill_metrics_store` in `tests/conftest.py`) — a test-constructed pool can never write the live store.

### 10.6 Precision Demotion (in the hint gate)

Inside the §9.5 skill gate, after dedup/cooldown, `SKILL_PRECISION_WEIGHT` triggers a **re-rank, not a hard drop** (`memory_hint/manager.py:900-927`, knobs `settings.py:1041-1050`). A skill's effective order is `score × w` where `w = max(SKILL_PRECISION_FLOOR, min(1, (loads+K)/(hints+K)))` with `K=SKILL_PRECISION_K=1.0` (Laplace smoothing) and `SKILL_PRECISION_FLOOR=0.10`. A heavy-hinted but rarely-loaded skill is softly demoted (surfaced lower) — but never buried below `FLOOR × score`, so a rare-but-correct skill stays promotable. When `SKILL_PRECISION_WEIGHT=0` the layer is a no-op and order stays score-descending.

### 10.7 Settings (knobs)

| Setting | Default | Purpose |
|---------|---------|---------|
| `skill_auto_invalidate_enabled` | `True` | Master switch for the whole rebalance/invalidate pass (`pool/core.py:319`). |
| `memory_hint_skill_autoload_threshold` | `3` | Hint-count threshold before auto-loading a repeatedly-hinted skill (`memory_hint/manager.py:382`). |
| `memory_hint_skill_autoload_enabled` | `True` | On/off for the auto-load above. |
| `SKILL_ACTIVE_TARGET_K` | `1.0` | Multiplier for the value-driven target `round(K × n_valuable)` (`settings.py:906`); continuity multiplier (OD-2). |
| `SKILL_ACTIVE_MIN_CAP` / `SKILL_ACTIVE_MAX_CAP` | `20` / `200` | Hard **eviction** floor/ceiling only (`settings.py:907-908`); they do NOT size the pool — see the value-bar note in §10.4. |
| `SKILL_PRECISION_WEIGHT` | `1` | Enable the hint re-rank (§10.6); `0` = off (`settings.py:1041`). |
| `SKILL_PRECISION_K` / `SKILL_PRECISION_FLOOR` | `1.0` / `0.10` | Smoothing pseudo-count / floor weight for the re-rank (`settings.py:1045,1050`). |
| `CANDIDATE_MIN_RATINGS` / `CANDIDATE_MAX_PENDING_DAYS` | `5` / `14` | Decision-gate bar for promoting/discarding an update candidate (`settings.py:921-928`). |
| `AGENT_CASCADE_SKILLS_METRICS_FILE` | `agents/global/skills-metrics.json` | Env override for the durable metrics store path; empty/unset = default. The test suite points it at a per-test temp file so the live store is never written. |
| `AGENT_CASCADE_DEBUG_SLOTS` | `0` (off) | Env switch to emit redundant per-module slot traces (`EndpointScheduler.acquire` internals, `SLOT_REACQUIRED`, router recovery, `last_released_endpoint`, `SECURITY_SLOT_*`), the per-turn `[MEMORY_HINT]` submit line, and toggle-off `[STATE_SAVE_SKIP]`/`[STATE_RESTORE_SKIP]` repeats. Set to `1` to re-enable. Off for routine DEBUG runs; deliberately independent of `AGENT_CASCADE_DEBUG` (`settings.py`; gated sites: `scheduler.py`, `engine/slot_lifecycle.py`, `slot_queue.py`, `security_handler.py`, `memory_hint/manager.py`). |
| `AGENT_CASCADE_DEBUG_HTTP` | `0` (off) | Sibling env log switch: raises `httpx`→INFO and `httpcore`→DEBUG (per-request wire trace); otherwise both stay at WARNING (failures only). Lives in `log.py` (configures third-party logger levels, not app call sites). |
| `AGENT_CASCADE_UNLOAD_UNUSED_TOOLS_POST_COMPRESSION` | `0` (off) | Opt-in post-consolidation unload of unused deferred (MCP) tools. After a successful L2 hierarchical consolidation (`compress_context` step 14, gated on the roll-up completing), drop discovered MCP tools not in the keep-set = MCP tools the instance successfully invoked since the last consolidation (tracked in `agent_instance._mcp_tools_used`, written by `engine/tool_execution.py`) ∪ named in the summary text; announce ONE `[SYSTEM] MCP_TOOLS_UNLOADED` marker queued onto the next tool result (zero new conversation messages), re-derived on reload by `session_io` scanning that exact prefix (last-writer-wins; the set is cleared at each consolidation as the window boundary). Offer guard: `engine/helpers.py:order_offered_tool_names`; tracking writer: `engine/tool_execution.py`; emit hook: `compression/core.py:_maybe_unload_unused_mcp_tools`; re-unlock pop: `tools/search_tools/tool_search.py`. Off ⇒ byte-identical append-only discovery (`settings.py`). |

Scoring internals (`q0`, `kq`, `n_half`, `g_half`, `r_floor`, `tau_turns`, `δq`, `n_min`, `fair_window_turns`) are module constants in `skills/scoring.py` / `manager.py`, not user settings.

### 10.8 API

| Endpoint | Purpose |
|----------|---------|
| `GET /api/skills` | List registered skills (`api_server.py:1611`). |
| `GET /api/skills/threshold` | Read the active skill threshold setting (`api_server.py:1619`). |
| `POST /api/skills/toggle` | Enable/disable a single skill (`api_server.py:1726`). |
| `POST /api/skills/migrate` | One-time metrics-store migration (`api_server.py:1740`). |

> **Not present here, by design:** there is no separate "zero-load suppression" gate in the hint pipeline. Suppression of never-used skills is handled here (the load-waste factor `w`, the `USELESS`/`BAD` classification, and the rebalance eviction), so the hint gate does not duplicate it.

### 10.9 Task-Aware Skill Cache (`manager.py`, prefetch + probation-priority eviction)

A speculative working-set cache that, at a root task boundary (and on a pool idle safety tick), **prefetches** inactive skills matching the task text (tagged `origin=probation`) and **evicts** over-target active skills in a probation-priority order. It is gated by two independent, env-backed switches so the default is a byte-for-byte no-op:

| Flag (`llm_cfg` key / `AGENT_CASCADE_*` env) | Default | Off-state | On-state |
|------|---------|-----------|----------|
| `skill_cache_active_enabled` (`SKILL_CACHE_ACTIVE_ENABLED`) | off | every cache method short-circuits before reading the pool — fully inert | machinery runs, computes decisions, records them |
| `skill_cache_commit_enabled` (`SKILL_CACHE_COMMIT_ENABLED`) | off | **shadow** — decisions are computed, logged, and recorded, but the pool is never mutated | decisions are **applied** (admit on prefetch, retire on evict) |

`skill_cache_commit_enabled` is consulted only when `skill_cache_active_enabled` is ON (the methods short-circuit first), so the master-switch contract is unchanged: cache OFF ⇒ commit is never read ⇒ inert regardless. The commit flag is resolved live at the two production call sites (`engine/core.py::_run_skill_cache_boundary` and `pool/core.py::_skill_cache_idle_loop`) via `SkillManager._cache_commit_enabled()`, so a `llm_cfg['skill_cache_commit_enabled'] = True` flip needs no restart. Recommended rollout: shadow-first soak (`active=1, commit=0`) reading the new telemetry slice, then flip `commit=1`.

**Telemetry** (read-only, surfaced as the `skill_cache` key of `/api/telemetry`): a single `_skill_cache_stats` dict on the `TelemetryCollector` (the manager keeps no copy) tracks `prefetch_admissions`, `evict_victims`, `evict_by_category` (`probation_expired`/`probation`/`demand`), `probation_promotions`, an `active_set_size` gauge, and the `shadow_decisions` vs `commit_decisions` split. Counters are recorded under the telemetry leaf lock only — never nested under the manager's `_metrics_lock`/`_write_lock` (the promotion record is deferred outside the metrics lock). Additive: a NEW top-level API key with a shape-stable `{}` fallback, existing telemetry fields and method signatures (`commit: bool = False`) untouched.

---

## 11. Tool System & MCP Discovery

Agent Cascade offers two classes of tools to the LLM:

- **Core tools** (file ops, `shell_cmd`, web, `call_agent`, `tool_search`, …) — always present in the offered `functions=` set, **except** a small opt-in subset listed in `dna.DEFERRED_TOOLS` (`call_cli_agent`, `media_gen`, `view_media`, `calculate`, `compress_context`), which is deferred like MCP tools and unlocked via `tool_search` (§11.2). Deferral is inert for any agent that lacks `tool_search`; protected tools (`tool_search`, `call_agent`, `dismiss_agent`) and hidden/internal tools are never deferred.
- **MCP tools** (from connected Model Context Protocol servers, e.g. `chrome-devtools`, `blender`) — *deferred*: they are **not** in the offered set until an agent discovers them.

### 11.1 Why MCP Tools Are Deferred

Offering every MCP tool on every call bloats the `functions=` payload (each tool definition is ~200–500 tokens). With dozens of MCP tools that is thousands of tokens per call for tools the agent rarely uses. Deferral keeps the offered set small (core tools only) and lets the agent pull MCP tools in on demand.

### 11.2 `tool_search` — On-Demand Discovery

`tool_search` is the discovery mechanism:

- **Search mode** (`query` non-empty): ranks the not-yet-unlocked MCP tools by BM25 relevance to the query and **unlocks** the top matches for the next call. Unlocked names are appended to the instance's discovered set, so they appear in the offered `functions=` set from the following turn.
- **Catalog mode** (`query` empty): a read-only listing of all *enabled* deferred tools — MCP tools grouped by server plus any opt-in core tools under a `core` group (one-line description each) — for orienting without unlocking anything.

Unlocks are **append-only** on the instance's discovered set; a tool, once discovered, stays offered for the rest of the session. The result carries a trailing JSON envelope (`{"tool_search": {"loaded": [...]}}`) that `session_io` re-derives on load, so a reloaded session offers the same tools.

### 11.3 The Cache-Bust Cost (Important)

The `functions=` array is serialized into the prompt **right after the system prompt** — i.e. inside the KV-cache prefix. Because the cache is strictly prefix-based:

- **Any change to the offered tool set** (unlocking a new MCP tool) **invalidates the entire prefix** → a full prefill of the whole conversation at ~0% cache hit.
- This is a **one-time cost per array change**: the first call after an unlock pays the full prefill; subsequent calls with the same tool set are back to ~97–99% cache hits.

**Trade-off:** deferral saves tokens on *every* call, but each unlock pays a full prefill. That is acceptable when unlocks are rare (a few per session) and not when an agent drip-unlocks tools one at a time — prefer a single `tool_search` that grabs everything the task will need.

> **Note:** an earlier plan claimed the "append-only discovered tail preserves the prefix." That is **false** for a prefix-based KV cache — appending to the serialized tool array changes the prefix, so *every* unlock is a full prefill. The deferral win is token savings, not cache preservation.

### 11.4 Lazy / on-use MCP connect (BUG_0310 follow-up)

Historically every enabled MCP server was connected **eagerly at boot** (`shared_init.initialize_mcp_servers`
→ `MCPManager().initConfig`), so a single slow `npx`/`uvx` spawn added its full connect+handshake to the
synchronous `mcp_connect` boot phase (~3.7 s warm median for the default two-server config — measured with
`plans/bug0310_probe.py`). Boot also disconnected nothing on tool-disable, so a fully-disabled server stayed a
live idle cost.

`AGENT_CASCADE_MCP_LAZY_CONNECT` (default **ON**) changes boot to a **park-at-boot, connect-on-first-use** model:

- **Boot parks every enabled server, connects ZERO.** `MCPManager().init_lazy` registers **stub tool objects** —
  real name/description/`{type,properties,required}` schema read from `config/mcp_tools_cache.json`, but with a
  sentinel `client_id` and no live client — into every template's `function_map`. Keeping stubs in the map is
  required: the deferred-tool universe that `tool_search` ranks/catalogs is `function_map ∩ is_mcp_tool`, so
  without stubs a parked server's tools would be undiscoverable. The `mcp_connect` phase now measures ≈0.
  If the cache is cold/stale for a server, boot spawns **one bounded one-shot daemon thread** (connect→
  `tools/list`→disconnect→park) to populate it *off* the boot thread; suppress with
  `AGENT_CASCADE_MCP_LAZY_CONNECT_TIMEOUT_S`/`AGENT_CASCADE_MCP_LAZY_COLD_INTERROGATE=0` (the latter is how
  `bug0310_probe.py` keeps the measured phase free of any real subprocess).
- **First use connects.** Two triggers: `tool_search` unlock (primary, fires a best-effort **off-thread**
  pre-warm so the search call never pays connect latency) and a **dispatcher pre-flight** in
  `tool_dispatcher._maybe_lazy_connect_mcp` (mandatory backstop — a *reloaded* session re-offers previously
  discovered MCP tools with no `tool_search` this turn). The pre-flight connects the server, whose live tools
  **overwrite** the stub in `function_map` before `_call_tool` re-reads it (same turn). A per-server
  `threading.Event` single-flight guard (not `_mcp_lock`, which is a plain non-reentrant `Lock`) makes
  concurrent first-use share one connect. Connect is bounded (`MCP_LAZY_CONNECT_TIMEOUT_S`, per-step) and
  best-effort: a failure leaves the stub, which returns the graceful "MCP server disconnected" error instead
  of wedging the turn. The pre-flight sets its own DMS `_in_blocking_tool` bound from
  `mcp_manager.lazy_connect_dms_bound` (= 2×timeout + teardown margin, always ≥ the real connect worst-case)
  so the holder is never DMS-killed mid-connect.
- **All-disabled → off.** `pool.set_ui_disabled_tools` calls `MCPManager().apply_ui_disabled`: when every tool
  of a server is disabled for **every** agent (individually, or via the `__all_mcp_tools__` sentinel), the server
  is suppressed (and disconnected if somehow live) so it is never connected. Re-enabling any of its tools
  restores it to parked. Config `enabled:false` is a separate, permanent suppression a tool-toggle never
  revives. v1 reads only the **UI** disable cache; template-config/baseline disables are v2 hardening.

**Kill-switch:** `AGENT_CASCADE_MCP_LAZY_CONNECT=0` restores the exact prior eager connect-at-boot path
(`shared_init` uses the untouched `mcpServers` handler; the off-hook is gated off), byte-for-byte.

---

---

## 12. External CLI Agents (`call_cli_agent`)

`call_cli_agent` runs an **external AI coding CLI** as a one-shot sub-agent: `docker run --rm … <image> <argv>`, capture stdout + exit code, return one result. The pipeline is harness-agnostic; only a small **adapter** is per-harness.

### 12.1 Components

| Layer | File | Responsibility |
|---|---|---|
| Tool schema | `prompts/dna.py` (`TOOL_METADATA['call_cli_agent']`) | `harness` enum, `task`, `workspace`, `extra_paths`, `model`, `status` |
| Adapter registry | `engine/cli_agent_adapters/` | Per-harness argv, presence probe, auth metadata, credential strip |
| Runner | `engine/cli_agent_runner.py` | Enable/OAuth gates, image build+refresh, docker argv, wall-clock timeout + teardown, log persistence, status |
| Async tracker | `async_shell_pkg/cli_agent_tracker.py` | Background execution path (`execution_mode='async'`) |
| OAuth login | `engine/cli_agent_oauth.py` | Manual `docker run -it` login command + auth re-check for key-less (OAuth) harnesses |

Adapters: `claude_code` (`claude -p`), `opencode` (`opencode run`), `antigravity` (`agy -p`), `copilot` (`copilot -p`). The registry key is the harness name; the binary token may differ (antigravity → `agy`). `copilot` authenticates with GitHub's `GITHUB_TOKEN` (a GitHub account token, **not** an AC LLM key) and exposes no model flag (the model follows the GitHub plan).

### 12.2 Auth models

Two shapes, declared by the adapter:

- **`auth_type = 'api_key'`** (`claude_code`, `opencode`, `copilot`) — the runner injects the single native env var via `docker -e <VAR>=<key>`; the key is read from `secrets.json` (`cli_<harness>_key`) and never enters `pool_settings` or the state broadcast. `copilot`'s var is `GITHUB_TOKEN` (a GitHub account token, not an AC key), so no AC credential is inherited.
- **`auth_type = 'oauth'`** (`antigravity`) — no env-var key exists. The CLI keeps an account store at `auth_volume_target` inside the container, so the runner mounts a **named Docker volume** there. A host bind-mount cannot work on Windows: the token lives in Credential Manager (`LegacyGeneric:target=gemini:antigravity`, DPAPI-bound) and a Linux container cannot read it.

OAuth volume settings:

| Key | Default | Meaning |
|---|---|---|
| `cli_agent_agy_auth_volume` | `cli_agent_agy_auth` (`M6_CLI_AGENT_AGY_AUTH_VOLUME`) | Named volume mounted at `/root/.gemini`. `''` / `'0'` = OFF (no volume). |

Before spawning, the runner probes the volume for a credential file (explicit candidates, then any `cred|token|auth`-named file under `antigravity-cli/`). Results are TTL-cached. Only a **definitive negative** blocks the run — with exit `126` and an actionable message; an indeterminate probe (docker unavailable) fails open.

### 12.3 Permission posture

`permission_posture='acceptEdits'` is the only posture the tool schema exposes; `bypass` exists for a future config opt-in. Because the container has no TTY, an approval prompt is unanswerable — antigravity's `acceptEdits` argv therefore also carries `--dangerously-skip-permissions`. Containment is owned by Docker, not the CLI: `--cap-drop=ALL`, `--security-opt=no-new-privileges`, memory/CPU/PID caps, and only the target workspace RW (plus optional read-only extra paths).

**Multiple host dirs.** `workspace` stays the single primary host path: mounted RW at `/workspace` and used as the `-w` workdir (unchanged). The optional `extra_paths` array adds further RW host dirs, each validated with the **same** per-path policy as the primary (default workspace or an extra RW path; read-only/out-of-base rejected) and mounted at `/extra_1`, `/extra_2`, … in order. An extra equal to the primary (by realpath) is skipped. When present, the CLI's task prompt is prefixed with `Additional read-write dirs mounted at: /extra_N -> <host path>` so it knows where they are; absent/empty `extra_paths` leaves the argv byte-identical to the single-mount recipe.

### 12.4 Interactive login (`agy`)

`agy`'s OAuth URL is **TTY-bound** — it is printed only in a real terminal — so it cannot be driven
from a piped one-shot container. The login is therefore **manual + re-check**:

- The Web UI **"Log in"** button asks the server for the one-time command (`cli_agent_oauth_manual_cmd`)
  and shows it in a copyable dialog. Run it in a real terminal: `docker run -it -v <volume>:/root/.gemini
  <image> agy`, complete the Google sign-in there, and the token is written into the shared volume. This
  is one-time; every later one-shot run mounts that volume and is zero-touch.
- After logging in, click **"Re-check auth"** (`cli_agent_oauth_recheck`), or just reload the panel — a
  recheck also fires on tab-open. It invalidates the cached volume probe, re-reads it, and emits a
  dedicated `cli_agent_oauth_status` message (`{harness, authenticated}`) that updates the "authenticated ✓" label.

Manual one-time login (headless server) — run against the same volume name:

```bash
docker run -it -v cli_agent_agy_auth:/root/.gemini cli_agent_agy agy
# complete the Google sign-in in the terminal; the token lands in the cli_agent_agy_auth volume
```

### 12.5 Rate limiting (provider anti-ban)

Provider accounts are the scarce resource here: several of them suspend an account that receives fast automated bursts. Every run start is therefore spaced **per harness** by `cli_agent_rate_limit_seconds` (default **5 s**, `0` = off).

- Enforcement point is the **spawn**, not the request: `run_cli_agent` (sync) and `CliAgentTracker._spawn_process` (async) call `_wait_for_start_slot(harness, interval)` immediately before `docker run`/`Popen`, after the concurrency slot is secured. Gated runs (disabled harness, unauthenticated volume) never consume a window.
- Each caller **reserves** its own start instant under a process-wide lock (`_reserve_start_slot`) and sleeps outside it, so a burst of N calls queues as `t, t+interval, t+2·interval …` instead of racing. A reserved-but-abandoned slot idles that window (never two provider requests inside one interval).
- Async mode still returns its Tool ID immediately — the wait happens on the tracking thread. The wall-clock timeout is measured from launch (same as a long semaphore wait), so a heavily queued run can consume its budget while waiting.
- `cli_agent_status` reports `rate_limit_seconds` and `next_run_in_seconds` per harness so a caller can pace itself instead of queuing blind. The rate clock is process-global (one Docker host = one provider account), keyed by harness — two harnesses sharing one provider account are not correlated.

### 12.6 Status surface

`cli_agent_status(pool)` returns, per harness: `enabled`, `auth_type`, `key_configured`, `image_present`, `quota_available`, `model`, `rate_limit_seconds`, `next_run_in_seconds` — plus `authenticated` (True/False/None) for OAuth harnesses. It spawns nothing and never raises; `system_info` renders the same snapshot.

---

## 13. Crash Forensics Capture

The `agent_cascade/crash_forensics.py` layer is a **capture-only** diagnostic subsystem installed
in `start_api_server.__main__` (immediately after `_install_stderr_tee()`). It maintains an
append-only, **flush-per-write** log at `logs/crash_forensic.log` (every line prefixed `[FOR]`).
It is **not** a supervisor: no watchdog, no service, no auto-restart, and it never changes server
control flow. Its sole purpose is to survive a hard process death and answer one question — *where
was the server, and what kind of death was it?* Every public call is `try/except: pass`-guarded and
a forensic failure can never crash or hang the server (the write lock is reentrant).

### What it captures (five mechanisms)

1. **Bracket markers** (`crash_forensics.mark()`): fine-grained ENTER/COMPLETE brackets around the
   blocking KV state-load (`KV_RESTORE_ENTER/COMPLETE/NON200/TIMEOUT/FAILED` in `state_ops`) and a
   coarse bracket around the slot-yield re-acquire restore
   (`SLOT_REACQUIRE_RESTORE_ENTER/COMPLETE` in `tool_dispatcher`).
2. **`threading.excepthook` wrapper** → `[FOR] THREAD_EXCEPTHOOK` (a worker thread died with an
   unhandled Python exception; wraps then delegates to the previous hook).
3. **`atexit` marker** → `[FOR] PROCESS_EXIT` (the process reached a clean shutdown).
4. **`faulthandler`** (`all_threads=True`, on its own fd) → C-level stack dump of every thread on a
   segfault / fatal signal.
5. **Windows native fatal filter** (`SetUnhandledExceptionFilter`) → `[FOR] NATIVE_FAULT` (code +
   faulting address) plus an optional minidump in `logs/crash_forensics/` (native AV/segfault).

In addition, the SIGINT graceful-shutdown handler calls `dump_all_threads(reason=signal …)` →
`[FOR] DUMP_ALL_THREADS_BEGIN/END` with a full per-thread stack snapshot, before the normal
shutdown sequence.

### Reading the log (bracket semantics)

The brackets turn a silent cutoff into a located, typed death:

- **`…_ENTER` without the matching `…_COMPLETE`** → the server died *inside* that blocking operation
  (for the KV path, mid state-load). What follows tells you the cause:
  - `[FOR] NATIVE_FAULT` → native access violation / segfault inside the op.
  - `[FOR] THREAD_EXCEPTHOOK` → unhandled Python exception (a *code-level* signature → reopen trigger).
  - `DUMP_ALL_THREADS reason=signal` → a Ctrl+C / SIGINT graceful-shutdown snapshot.
  - **Nothing after ENTER** (clean cutoff, no fatal marker) → an **external hard kill**.
- **`…_COMPLETE` followed by `_NON200`** → the state-load returned a non-200 (the request completed;
  this is the A8 case where COMPLETE means "result returned", not "success").

### Configuration

| Env var | Default | Purpose |
|---|---|---|
| `AGENT_CASCADE_CRASH_FORENSICS` | `1` | Master kill switch. `0` disables the entire layer (`install()` returns False; no file, no hooks). |
| `AGENT_CASCADE_CRASH_FORENSIC_MAX_BYTES` | `2000000` | **Informational size hint only** — logged, never used to rotate or move the file (the handle stays open for process life). `0` turns the size note off; there is no on-write rotation. |

### Honest limitation

`taskkill /F`, a window-close that triggers `TerminateProcess`, and an OS-level power kill run **no
user code** — no in-process handler (faulthandler, `atexit`, or the native filter) gets a chance to
fire. For those deaths the log can only show the **last bracket entered and never completed**; it
cannot record the kill itself. That bracket location is the ceiling of what any in-process layer can
capture — distinguishing "died inside the state-load, externally killed" from every other cause is
the whole point of the design.

---

## Appendix: Quick Reference

### Configuration Defaults (`PoolSettings`)

| Setting | Default | Description |
|---------|---------|-------------|
| `idle_timeout_seconds` | 1600 | Auto-dismiss regular agents after this much inactivity |
| `system_agent_idle_timeout_seconds` | 300 | Auto-dismiss system agents (Compressor, Security) after this much inactivity |
| `idle_check_interval` | 60 | Check for idle agents every N seconds |
| `compression_force_threshold` | 96.0 | Force compression at X% token usage |
| `compression_warning_threshold` | 90.0 | Warn agent at X% token usage |
| `compression_timeout` | 120 | Max seconds for compression to complete |
| `compression_consolidation_threshold` | 8 | Trigger L2 consolidation when marker count reaches this value |
| `compression_max_consolidation_tokens` | 100,000 | Abort consolidation if input summaries exceed this token count |
| `self_compression_enabled` | false | Same-agent L1 summarization for a prefix-cache hit (BUG_0631; default OFF, falls back to the Compressor agent) |
| `security_check_timeout` | 120 | Max seconds for Security Advisor response |
| `max_auto_rollbacks` | 5 | Max loop recovery retries before escalation |
| `cli_agent_timeout` | 1800 | Hard wall-clock cap per `call_cli_agent` run (seconds) |
| `max_cli_agent_children` | 2 | Concurrent external-CLI containers |
| `cli_agent_agy_auth_volume` | `cli_agent_agy_auth` | Docker volume holding agy's OAuth store ('' / '0' = off) |
| `cli_agent_rate_limit_seconds` | 5 | Minimum spacing between starts of the same harness (seconds; 0 = off) |

### Agent Instance Lifecycle

```
Created (pool.instances[name] = AgentInstance)
       │
       ▼
Active Execution ──→ Phases 1-5 repeat until completion
       │
       ├── Halt ──→ Paused at phase boundary ──→ Resume ──→ Continue execution
       │
       ├── Idle Timeout ──→ Auto-dismiss (removed from pool, JSONL preserved)
       │
       ├── Resurrection ──→ Restored via call_agent(..., log_file=...)
       │
       └── Termination ──→ Removed from pool, session ends
```

### File Locations

| Component | Primary File(s) |
|-----------|----------------|
| AgentPool + Managers | `agent_pool.py` is a **facade** re-exporting `from .pool.core import AgentPool`. Real implementation is the package `pool/` (e.g. `core.py`, `conversation_map.py`, `parallel_manager.py`, `idle_manager.py`, `logger_mgr.py`, `slots.py`, `lifecycle.py`, `session_io.py`, `config_persist.py`, `rollback.py`) |
| ExecutionEngine | `execution_engine.py` is a **facade** re-exporting `from agent_cascade.engine.core import ExecutionEngine`. Real implementation is the package `engine/` (e.g. `core.py`, `run_loop.py`, `turn_setup.py`, `llm_call.py`, `response_pipeline.py`, `tool_execution.py`, `slot_lifecycle.py`, `compression_exec.py`, `auto_skill.py`) |
| Loop Detection | `loop_detection.py` is a **deprecated stub** (holds only `LoopDetectedError`). Real detectors: `exact_loop_detect.py` (Tier 1 exact), `tool_loop_detect.py` (Tier 2 fuzzy), `inner_loop_detect.py` + `two_phase_loop_detect.py` (intra-generation) |
| API Server | `api_server.py` (single file; also hosts the config/control REST surface and MCP config — see §3.4) |
| API Router | `api_router.py` is a **facade** re-exporting `from agent_cascade.api_router_pkg.router import APIRouter`. Real implementation is the package `api_router_pkg/` (e.g. `router.py`, `scheduler.py`, `endpoints.py`, `breaker_gate.py`, `helpers.py`) |
| MCP Server Config | `config/mcp_servers.json` (raw servers-map; `enabled` defaults true when absent) — served by `api_server.py` MCP routes (see §3.4) |
| Compression | `compression/core.py`, `compression/agent_invoker.py` (also `handler.py`, `helpers.py`) |
| Memory-Hint System | `memory_hint/manager.py`, `memory_hint/matcher.py`, `memory_hint/vault.py`, `memory_hint/stats.py` (see §9) |
| Skill System | `skills/manager.py`, `skills/scoring.py`, `skills/matcher.py`, `skills/advisor.py`, `skills/parser.py`; tools `tools/custom/{scan_skills,load_skill,propose_skill}.py`; durable store `agents/global/skills-metrics.json` (see §10) |
| Agent Base Classes | `agent_cascade/agent.py`, `agent_cascade/agent_instance.py`, `agent_cascade/agents/fncall_agent.py`, `agent_cascade/agents/assistant.py` |
| Tools | `tools/*.py` |

### Tool-Argument Dispatch Gate (BUG_0411)

Before any generic tool executes, `ToolDispatcher._validate_tool_args` (the single
dispatch gate) parses and schema-validates the call's arguments via
`tool_obj.validate_args()` — running the same `pre_validate_args` alias normalizers
(read_file `offset`→`start_line`, edit_file `old/new_string`, write_file content
aliases, delete_file list→`paths`, shell_cmd `async_mode`→`execution_mode`) the tool's
own `call()` will see — so a malformed call is rejected **before any side effect** with
a self-diagnosing `ToolArgumentValidationError` (`reason` ∈ {truncated_json,
invalid_json, missing_required, unknown_parameter, type_mismatch, schema}) instead of
running with silently-wrong defaults. The engine renders it as `ERROR: …` with
`tool_success=False` and carries `reason` in telemetry.

Per-tool opt-out is `arg_gate` ('skip' = never gate, 'lenient' = log a rejection but
don't block for advisory-only schemas); the gate is never disabled per-tool otherwise.
Kill-switches (env, default ON): `AGENT_CASCADE_TOOL_ARG_VALIDATION=0` disables the
whole gate (pass-through); `AGENT_CASCADE_TOOL_ARG_VALIDATION_MCP=0` skips MCP tools.
A tool whose *schema* is broken (`jsonschema.SchemaError`) is logged and skipped — the
tool's bug, not the caller's. Tests: `tests/test_tool_arg_dispatch_gate.py`,
`tests/test_tool_pre_validate_args.py`, `tests/test_tool_registry_gate_coverage.py`.

### Testing & CI

Test selection, capability markers (`requires_docker`, `heavy_concurrency`, `windows_only`, `skip_if_no_local`), pytest plugins, and the CI job matrix are documented in **`docs/ci_testing.md`** — see it rather than duplicating the policy here.

## 14. Log & Knowledge Index (FTS5)

SQLite FTS5 full-text index over session logs (JSONL) and knowledge files (memory vaults + skills). Opt-in via `enable_log_index` (default `False` — zero overhead when off).

**Module:** `agent_cascade/log_index/`
- `indexer.py` — incremental indexing (inode-gated fast-path for appends; full rescan on compaction/replace). Two FTS5 tables: `log_entries` (instance, timestamp, role, content) and `knowledge_entries` (name, type, description, content).
  - Because `file_path`/`path` are UNINDEXED, deleting by them scans the whole FTS table. Log rows get explicit monotonic rowids from `log_index_state.next_rowid` (never reused across size-cap eviction) and per-file rowid ranges in `log_file_ranges`; rescans and dead-file prune delete by range, falling back to a chunked `file_path IN (...)` scan for legacy DBs (an append on an untracked legacy file forces a full rescan to rebuild ranges).
  - Dead-file prune batches deletes and reuses the paths the index pass confirmed present (`live_*_paths`), skipping duplicate `Path.exists()` stats only for those files; meta entries not seen this pass still get the filesystem check.
  - Manifest enumeration caches resolved log pointers by manifest stat identity (path/mtime/size/inode/log_dir), avoiding re-parsing every `.session.json` (including embedded `stack_state`) on each pass while unchanged.
- `search.py` — `search_logs()`, `search_knowledge()`, `search_all()` (within-source-rank round-robin interleave). `SearchHit` dataclass, `SearchError` for bad FTS5 syntax.
  - `instance` and knowledge `source` filters are pushed into the FTS5 MATCH as `q NOT (q NOT column : "value")` before the exact SQL filter, so the column filter restricts work without adding the filter phrase to bm25 term scoring; punctuation-only values fall back to SQL-only filtering. `search_all()` shares one read connection across both corpus queries; WAL mode is set by the writer only (read connections do not issue the write-mode pragma).

**Wiring:**
- `PoolSettings.enable_log_index: bool = False` — persisted via `pool_settings.json`
- `read_logs` tool: new `search` param (FTS5 query) + `source` filter (`'log'`|`'memory'`|`'skill'`|omit). `log_file` becomes optional when searching.
- REST: `GET /api/logs/search?q=...&source=...&instance=...&role=...&limit=20` (403 when disabled, 400 bad syntax, 200 results)

**Knowledge scan roots:** Caller builds `vault_roots` via `discover_vaults(operation_manager)` and `skill_root` from the skill manager. The indexer does not discover vaults itself.

**Index DB location:** `<session_log_dir>/log_index.db` (instance-scoped, inherits `AGENT_CASCADE_INSTANCE_ID` isolation).

## 10. Behavioral Anomaly Monitor (Sidecar)

**Module:** `agent_cascade/monitor/`

A non-LLM passive observer that watches each agent instance's action stream (tool calls, file writes, test runs) and fires intervention signals when behavioral anomalies are detected. No LLM in the detection loop; all 4 detectors use regex, set operations, and sliding-window counting (O(1) per turn).

**Detectors:**

| Anomaly | Heuristic |
|---------|-----------|
| `SEMANTIC_LOOP` | Same file touched ≥3× in last 5 turns (sliding window, configurable) |
| `GOAL_DRIFT` | Jaccard similarity between task keywords and last-3-turns tool-call targets < 0.2 |
| `HALLUCINATION` | Final message contains success-claim patterns ("tests pass", "fixed", "resolved") but no test-run or file-write tool call in last 5 turns |
| `STUCK` | Same exception (type + message prefix) ≥3× in last 6 turns with no new approach |

**Intervention tiers** (auto-selected from signal confidence):
- `warn` (confidence < 0.6): log a `[MONITOR]` line. No action.
- `pause_and_redirect` (0.6–0.8): inject a system message into the agent's next turn.
- `terminate_and_escalate` (> 0.8): terminate the instance, notify the orchestrator.

**Usage:**
```python
from agent_cascade.monitor import BehavioralMonitor, AnomalyType

monitor = BehavioralMonitor()
monitor.set_task_keywords("worker1", "Fix the login bug in auth.py")
signals = monitor.on_turn("worker1", turn_data)
for sig in signals:
    if sig.suggested_action == "terminate_and_escalate":
        pool.terminate("worker1", reason=f"behavioral_anomaly: {sig.anomaly}")
```

**Constraints:** Purely additive, default OFF (the monitor does nothing unless explicitly instantiated and called). No new pool settings, no new dependencies (stdlib only). Bounded memory: 20 turns per instance max. The monitor is a passive observer — it reads turn data and fires signals; it does not modify agent execution.
