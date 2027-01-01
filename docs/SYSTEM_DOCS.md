# Agent Cascade — System Architecture

**Architecture:** Unified Single-Instance Model
**Last Updated:** 2027-01-01

> This document is the **high-level map** of Agent Cascade's architecture: what the major components are, how they fit together, and which package/file owns each concern. For exact signatures, line numbers, default constants, and env-backed knobs, check the source directly (primarily `agent_cascade/settings.py`, `agent_cascade/settings_registry.py`, and the modules listed in [§8 Repository Map](#8-repository-map)). For test/CI policy, see `docs/ci_testing.md`.

---

## Table of Contents

1. [Overview & Design Principles](#1-overview--design-principles)
2. [System Topology](#2-system-topology)
3. [Core Runtime Components](#3-core-runtime-components)
   - [3.1 AgentInstance](#31-agentinstance)
   - [3.2 AgentPool & Delegated Managers](#32-agentpool--delegated-managers)
   - [3.3 ExecutionEngine](#33-executionengine)
   - [3.4 API Server, MCP Config & Auth Gate](#34-api-server-mcp-config--auth-gate)
   - [3.5 API Router & Scheduler](#35-api-router--scheduler)
   - [3.6 Agent Templates, Souls & System Prompt Assembly](#36-agent-templates-souls--system-prompt-assembly)
4. [Data Flow & State Management](#4-data-flow--state-management)
   - [4.1 End-to-End Request Flow](#41-end-to-end-request-flow)
   - [4.2 Inter-Agent Communication](#42-inter-agent-communication)
   - [4.3 State Broadcasting & Authoritative Settings](#43-state-broadcasting--authoritative-settings)
   - [4.4 Session Persistence & Resurrection](#44-session-persistence--resurrection)
   - [4.5 Fleet Snapshots & Stack Swap](#45-fleet-snapshots--stack-swap)
5. [Execution & Safety Mechanisms](#5-execution--safety-mechanisms)
   - [5.1 Context Compression & L2 Consolidation](#51-context-compression--l2-consolidation)
   - [5.2 Loop Detection & Recovery](#52-loop-detection--recovery)
   - [5.3 Parallel Execution & Effort Control](#53-parallel-execution--effort-control)
   - [5.4 Async Tool Architecture](#54-async-tool-architecture)
   - [5.5 Halt, Pause, Resume & Stop Cancellation](#55-halt-pause-resume--stop-cancellation)
   - [5.6 Auto-Dismiss & Resurrection](#56-auto-dismiss--resurrection)
   - [5.7 Approval, Security Review & Defense-in-Depth](#57-approval-security-review--defense-in-depth)
   - [5.8 Smart Truncation & System Notification Queues](#58-smart-truncation--system-notification-queues)
   - [5.9 Media Auto-Captioning (Omni-Multimodal)](#59-media-auto-captioning-omni-multimodal)
   - [5.10 AFK Idle Oversight (`AFK_Admin`)](#510-afk-idle-oversight-afk_admin)
   - [5.11 Grep Search & Scope Filtering](#511-grep-search--scope-filtering)
6. [Knowledge, Memory & Extensibility](#6-knowledge-memory--extensibility)
   - [6.1 Memory-Hint System](#61-memory-hint-system)
   - [6.2 Skill System](#62-skill-system)
   - [6.3 Tool System, Validation Gate & Deferred MCP Discovery](#63-tool-system-validation-gate--deferred-mcp-discovery)
   - [6.4 External CLI Agents (`call_cli_agent`)](#64-external-cli-agents-call_cli_agent)
   - [6.5 Log & Knowledge Index (FTS5)](#65-log--knowledge-index-fts5)
7. [UI, Isolation & Diagnostics](#7-ui-isolation--diagnostics)
   - [7.1 WebUI Architecture](#71-webui-architecture)
   - [7.2 Parallel Instance Separation & Directory Overrides](#72-parallel-instance-separation--directory-overrides)
   - [7.3 Crash Forensics Capture](#73-crash-forensics-capture)
   - [7.4 Behavioral Anomaly Monitor (Sidecar)](#74-behavioral-anomaly-monitor-sidecar)
8. [Repository Map](#8-repository-map)

---

## 1. Overview & Design Principles

Agent Cascade is a modular multi-agent orchestration system that delegates complex tasks across specialized AI agents (orchestrator, coder, researcher, security advisor, compressor, admin, etc.) while streaming full live visibility to a WebUI and optional Telegram bridge.

### The Unified Single-Instance Model

Earlier designs suffered from **structural duality** — separate code paths for the "main" orchestrator and sub-agents, forcing every feature to be implemented twice. Agent Cascade eliminates that duality:

> **Every agent instance — including the root orchestrator — is an instance of the same class (`AgentInstance`), managed by the same pool (`AgentPool`), reading from the same data structures, and executing through the same loop (`ExecutionEngine.run()`).**

```
OLD (Dual Paths)                        NEW (Unified)
┌──────────────────────────┐            ┌──────────────────────────┐
│ Main Agent Path          │            │ Single Execution Loop    │
│  - separate history      │            │  ExecutionEngine.run()   │
│  - separate runner       │     →      │  (one path for all)      │
├──────────────────────────┤            ├──────────────────────────┤
│ Sub-Agent Path           │            │ AgentPool                │
│  - separate dict/state   │            │  - instances dict        │
│  - separate streaming    │            │  - single state source   │
└──────────────────────────┘            └──────────────────────────┘
```

### Core Design Rules

1. **No special inheritance for the orchestrator.** All agent types extend the same base (`Assistant` ← `FnCallAgent`).
2. **One execution loop.** A stateless `ExecutionEngine.run()` handles every turn for every agent.
3. **Single source of truth for state.** Conversation history lives exclusively in `pool.instances[name].conversation`; the API server never maintains its own copy.
4. **`call_agent` is a regular tool.** Delegation goes through standard tool dispatch into the pool.
5. **The API server is a broadcaster and control surface, not an execution engine.** It snapshots pool state over WebSocket and serves config/control REST endpoints.
6. **Minimal memory loss & recoverability.** Truncation, compaction, and summarization keep the full raw history reachable on disk (append-only JSONL logs).

---

## 2. System Topology

```
                     ┌───────────────────┐   ┌───────────────────┐
                     │      WebUI        │   │  Telegram Bridge  │
                     │  (web_ui/, WS)    │   │ (telegram_bridge) │
                     └─────────┬─────────┘   └─────────┬─────────┘
                               │ WS / REST             │ notifications &
                               ▼                       │ /yes /no /stack
                ┌──────────────────────────────────────┴──────────┐
                │            API Server (api_server.py)           │
                │   auth gate (auth.py) · audit log (audit.py)    │
                │   WS broadcaster · config/control REST surface  │
                └───────────────────────┬─────────────────────────┘
                                        │ enqueue / snapshot
                                        ▼
                ┌─────────────────────────────────────────────────┐
                │               AgentPool (pool/)                 │
                │  instances · templates · queues · halt sets     │
                │  managers: Parallel · Logger · Idle             │
                └──────────┬──────────────────────────┬───────────┘
                           │ drives                   │ background
                           ▼                          ▼
                ┌─────────────────────┐    ┌──────────────────────┐
                │   ExecutionEngine   │    │  Supporting Services │
                │      (engine/)      │    │  - MemoryHintManager │
                │  5-phase turn loop  │    │  - SkillManager      │
                └────┬───────────┬────┘    │  - Snapshot/StackSwap│
                     │           │         │  - FTS5 LogIndex     │
         tool calls  │           │ LLM     │  - CrashForensics    │
                     ▼           ▼         └──────────────────────┘
        ┌────────────────┐  ┌─────────────────────────┐
        │ ToolDispatcher │  │   APIRouter             │
        │  - file/shell  │  │   (api_router_pkg/)     │
        │  - grep        │  │  failover · scheduler   │
        │  - MCP (lazy)  │  │  fleet rate limiter     │
        │  - CLI/Docker  │  │  omni media captioning  │
        │  - media_gen   │  └────────────┬────────────┘
        │  - approval    │               │
        └────────┬───────┘               ▼
                 ▼               ┌───────────────┐
         JSONL logs / disk       │ LLM Providers │
         config/ · workspace/    │ & KV backends │
                                 └───────────────┘
```

---

## 3. Core Runtime Components

### 3.1 AgentInstance

The fundamental unit of computation in the system (`agent_cascade/agent_instance.py`). Represents any running or idle agent regardless of role:

- **Identity & lineage:** `instance_name` (unique, e.g. root `"Maine"` or children like `"Coder1"`), `agent_class` (template name), `parent_instance`, `trace_id` (delegation-tree trace), `kv_birth_ts` (per-session KV save-key birth timestamp), `prompt_cache_key` (per-instance UUID4 hex routing key minted in `__post_init__`; carried verbatim across snapshot/session restore and never re-minted on reuse, while `force_fresh` / active replacement mint a new key).
- **State:** `conversation` (full cumulative `List[Message]` — single source of truth), lifecycle `state` (`IDLE`, `RUNNING`, `SLEEPING`, `COMPLETING`, `TERMINATED`), activity timestamps, `max_turns`.
- **Compression state:** cumulative summary and latest marker index.
- **Per-instance transient state:** notification queues (`_tool_warnings`, `_cache_notifications`, `_pending_notifications`), discovered MCP tools, memory-hint dedup/cooldown sets, loop-detection counters, effort override.

Halt state does **not** live on `AgentInstance`; it lives in `AgentPool`'s halt sets so pause/resume has a single source of truth across threads.

### 3.2 AgentPool & Delegated Managers

The central registry and coordinator (`agent_cascade/pool/`, re-exported via facade `agent_pool.py`).

- **Owned directly:** `instances` registry, pre-loaded `templates`, `PoolSettings`, per-agent `message_queues`, and halt sets (`_halted_instances`, `_compression_halted`, `_manual_halt_refcount`).
- **Delegated managers:**

| Manager | Responsibility |
|---------|----------------|
| `ParallelAgentManager` | Concurrent sub-agent execution, thread pool coordination, active stack tracking |
| `LoggerManager` | Per-instance JSONL logger creation, session recovery from disk, compression sync |
| `IdleManager` | Background idle detection and non-destructive auto-dismissal of inactive agents |

### 3.3 ExecutionEngine

Stateless, unified turn loop (`agent_cascade/engine/`, re-exported via facade `execution_engine.py`). Receives an `AgentInstance` and yields state updates across five phases:

```
Phase 1: _setup_turn()           Prepare system prompt, manual commands, LLM-visible slice
   │
   ▼
Phase 2: _pre_llm_checks()       Stop/halt checks, drain async queue, compression, loop detection
   │
   ▼
Phase 3: _call_llm_with_         Invoke LLM via APIRouter with active tool definitions,
         injection()             stream response deltas, run inner-loop detector
   │
   ▼
Phase 4: _process_response()     Normalize output, handle truncation auto-continue,
                                 validate & execute tool calls, assemble tool results
   │
   ▼
Phase 5: _post_turn_checks()     Check final answer / pending parallel children, drain queue
   │
   └──► loop to Phase 2 or finalize
```

**Run-end queue contract:** On a terminal stop (user Stop / dismissal / superseded run), `_run_finalize` drains remaining queued messages. On normal completion, a message that arrived in the final race window stays queued so the API run-end hook immediately triggers a follow-up turn instead of silently dropping it.

### 3.4 API Server, MCP Config & Auth Gate

`agent_cascade/api_server.py` (with WebSocket handlers in `ws_handlers.py` and config mutation handlers in `config_handlers.py`) serves as the WebSocket state broadcaster and HTTP control plane.

**Responsibilities:**
- Broadcast periodic state snapshots and lightweight streaming deltas over WebSocket.
- Ingest user messages and enqueue them into the target instance's queue.
- Orchestrate Security Advisor verdicts for approval-gated tool calls.
- Expose REST endpoint families for configuration and control:
  - `/api/endpoints` — LLM endpoint list, priorities, bulk updates
  - `/api/mcp-config`, `/api/mcp-status`, `/api/mcp-toggle` — external MCP server config and live connect/disconnect
  - `/api/image_gen*`, `/api/media_gen*` — pluggable media generation backends (Stable Diffusion, ComfyUI, TTS)
  - `/api/skills*` — skill listing, threshold, toggle, metrics migration
  - `/api/sessions`, `/api/session/restore`, `/api/stacks*`, `/api/state/save`, `/api/state/load` — session & fleet snapshot control
  - `/api/restart`, `/api/approve`, `/api/reject`, `/api/afk`, `/api/auto_security` — runtime controls
  - `/api/telemetry*`, `/api/logs/search`, `/api/find_file`, `/api/parse` — diagnostics and search

**What it does not do:** hold conversation copies, run agent loops, manage agent lifecycle, or perform compression/loop detection.

**MCP Server Configuration:** `config/mcp_servers.json` is the single source of truth for configured MCP servers and their `enabled` flag (defaulting to enabled if omitted). Live connection state is read separately from `MCPManager`. In the WebUI, MCP settings live in an on-demand `sub-mcp-config` tab excluded from sub-agent tab cleanup.

**Network Security & Auth Gate:** Loopback-only (`127.0.0.1`) by default. A global middleware (`auth.py`) and append-only audit log (`audit.py`) stay inert on a loopback bind with no keys configured, and enforce admin/viewer API keys (`X-API-Key`, `Authorization: Bearer`, or `?api_key=`) whenever exposed beyond loopback or when keys are set. Non-loopback bind without a key fails closed at boot. See `docs/secure-remote-control.md`.

### 3.5 API Router & Scheduler

Multi-endpoint failover and concurrency layer (`agent_cascade/api_router_pkg/`, re-exported via facade `api_router.py`).

- **Multi-endpoint failover:** Routes calls across configured API keys/bases per agent class priority list and retries failures on fallback endpoints. A successful off-head fallback also enqueues one concise `[ENDPOINT FALLBACK]` notice naming the failed and active endpoints onto the canonical per-instance `_tool_warnings` system-notification queue via `_queue_tool_warning` (same path/drains as memory hints); `system_info`'s `--- Endpoint Health ---` section remains the on-demand health view.
- **Endpoint selection invariants:** The chain is Tier-1 priority endpoints (only live IDs; invalid IDs are pruned on load, and sentinel-only `USE_LAST_ENDPOINT` agents are never Tier-3 eligible) → Tier-1.5 opted-in last-active → Tier-3 last-successful (must still match an enabled endpoint on normalized base + model + api_key) → Tier-4 global default (appended only when non-empty and not a duplicate normalized base/model identity). Per-instance cursor rotation applies to the non-default tier list before cooldown/blacklist filtering and never promotes Tier-4. Endpoint update/remove purges health, blacklist, failure, committed/held and Tier-3 state for the affected identities; call settings and tiered-routing weak/strong targets ignore disabled endpoints. Preferred endpoints prepend only when enabled, not blacklisted and not cooling, dedup on normalized base + model, and inject the general token limit when the endpoint has none.
- **Concurrency scheduler (`scheduler.py`):** Per-endpoint slot limits (`-1` unlimited, `0` sequential shared slot to avoid cache thrashing, `N > 0` parallel slots) with dead-man's-switch activity windows. `get_effective_slot_info` / `get_effective_concurrency` / `get_agent_slot_info` / `get_effective_max_tokens` share one canonical chain/cursor/preferred resolver with normalized pool keys, and `call_with_fallback` syncs the sticky slot to the actual attempted endpoint config/concurrency. `EndpointScheduler.find_slot_holder()` scans every pool authoritatively so leaked-permit recovery and holder diagnostics find the owning pool even when an instance's endpoint cursor has rotated.
- **Fleet rate limiter (opt-in, `fleet_limiter.py`):** Coordinates parallel agents sharing an `api_base` with a reservation-based RPM token bucket, optional aggregate TPM pre-throttle, and shared reactive HTTP 429 cooldown honouring `Retry-After`.
- **Instance-scoped persistence:** Endpoints, `agent_priorities`, and `default_llm_cfg` persist to `config/api_endpoints.json` (or `api_endpoints_<id>.json` with instance ID). Pytest runs under a `test_<pid>` instance ID and is hard-blocked from touching the live single-instance config.

### 3.6 Agent Templates, Souls & System Prompt Assembly

Templates are pre-configured `Assistant` instances (base chain: `FnCallAgent` → `Assistant` → agent class) discovered at pool init via `agent_factory.py` and stored in `pool.templates`. Built-in roles include `Orchestrator`, `coder`, `researcher`, `Security`, `Compressor`, and `Admin`.

**Canonical System Prompt Assembly (`engine/system_prompt.py`):**
Every path that creates or refreshes `conversation[0]` — fresh root/job creation, child spawn, soul refresh, per-turn refresh, and chapter rotation — routes through `build_instance_system_prompt(pool, instance)`. It composes the prompt from one soul base plus fixed top-level `## ` sections:

```
You are <instance>.            ← identity line
<soul body>                    ← template soul text (or bespoke override)
## Session Metadata            ← supervisor, system, working dir, extra paths
## AVAILABLE AGENTS            ← agent-class registry + advanced feature notes
## Active Skills               ← full injected skill bodies
## Trust Boundary              ← present only when untrusted-output wrapper is ON
```

Section updates use `upsert_section` (insert or replace, byte-identical when unchanged to preserve KV-cache prefixes). Restored sessions pin their extra paths via `_saved_work_folders` so refreshes do not narrow session paths. Soul refreshes (`refresh_agents()`) rebuild `conversation[0]` from the fresh soul base while re-deriving all other sections from their live owners. A warm-reuse instance (`WARM_REUSE_INSTANCE_NAMES`) stays frozen after a soul-refresh rewrite so the reuse acquire gate (which requires a frozen prompt) stays eligible instead of permanently falling back to per-rid spawns.

---

## 4. Data Flow & State Management

### 4.1 End-to-End Request Flow

```
User (WebUI / Telegram)
  │  WebSocket message
  ▼
API Server ──► pool.message_queues[instance]
                    │
                    ▼
ExecutionEngine.run() (Phases 1–5)
  ├── Phase 2: drain queue, pre-LLM checks (compression, loop detection)
  ├── Phase 3: LLM call via APIRouter (streamed response)
  └── Phase 4: tool validation & execution, JSONL append
                    │
                    ▼
API Server broadcasts state / stream_update ──► WebUI renders live
```

**LLM request config merge:** `engine/llm_call.py::_build_merged_cfg` layers template, per-instance override, endpoint config, and live router settings, then injects the instance's `prompt_cache_key` for OAI-compatible backends only (`BaseChatModel.support_prompt_cache_key`, true on `TextChatAtOAI` / Azure / Qwen OAI adapters). An explicit non-empty key from the template, override, endpoint, or endpoint `extra_body` takes precedence; local non-OAI backends never receive the field. `llm/oai.py::ALLOWED_LLM_PARAMS` lets it through both `_chat_stream` and `_chat_no_stream` to the SDK `chat.completions.create` call.

### 4.2 Inter-Agent Communication

All `call_agent` invocations are **async-by-default**:

1. Caller invokes `call_agent` → `tool_dispatcher.py` checks if the caller already holds a concurrency slot. Child slot info is resolved cursor-aware (`get_effective_slot_info`), and collision checks compare normalized pool keys against the caller's actual held `_slot_key`.
2. **Async path (default):** `pool.register_async_call()` → `AsyncToolRegistry` → `ThreadPoolExecutor` runs child `ExecutionEngine.run()`. Caller continues and may enter `SLEEPING` until results arrive.
3. **Sync fallback (deadlock prevention):** If the caller already holds a slot that a child needs, execution runs inline via `_run_child_sync()`. The caller yields its slot through the shared `yield_caller_slot()` helper (`slot_yield_utils.py`) and re-acquires it in `finally` only if a real yield occurred. Path 2 leak recovery finds and releases a leaked permit from its authoritative owning pool (`find_slot_holder`), and `describe_pool_holders()` reports that pool's holders.
4. Completion results are delivered through `pool.message_queues` and drained by the caller as `[Parallel Agent ...]` messages.
5. **External steering provenance:** user messages (WS/REST/runner) and agent messages (`send_message`, active-instance `call_agent`, outbox replay) are enqueued with sender metadata (`steering_provenance.py`). Messages actually injected into a child while its enclosing `run_child_core` capture is open (drain/inject paths in `engine/core.py` and `engine/run_loop.py`) are recorded per child; the final `call_agent` result then carries a deduplicated `<system-notification>` block naming the external sender(s) and pointing at the child log (failure/stop paths carry the sender summary in `_failure_detail`). Untagged framework/async-result messages, pre-run/idle-queued messages, and non-injected/discarded batches never trigger the notice.

### 4.3 State Broadcasting & Authoritative Settings

The API server pushes two primary frame shapes over WebSocket:
- `state` — full serialized snapshot (initial connect, structural changes, recovery).
- `stream_update` — lightweight streaming delta during active generation.

`is_partial=True` frames merge messages in place (protected by a stale-count guard); `is_partial=False` frames replace agent state wholesale (used for structural changes or when history shrinks after compression). If the WebSocket send queue overflows, stale `stream_update` deltas are purged while preserving structural events and triggering a fresh full snapshot.

**Backend-authoritative settings (`agent_cascade/settings_registry.py`):**
Every user-configurable setting is declared once as a `SettingSpec` (kind, type, default, persist bucket, handler, broadcast flag, sensitivity). That single table drives delta validation, the `pool_settings` broadcast snapshot, and `GET /api/settings`:
- `pool` / `extra` keys → `config/pool_settings.json`
- `llm` keys → `config/api_endpoints.json::default_llm_cfg` (`api_key` is sensitive and never broadcast)
- `session` keys → `config/session_state.json`

**media_gen settings** are an `extra` registry key stored as the top-level `media_gen` object in `config/pool_settings.json` (`agent_cascade/media_gen_config.py` is the shared store; read/write is serialized under the pool-settings lock and `_save_pool_settings` re-attaches the key). It is `broadcast=False` (the UI loads it through `GET /api/media_gen`, not the state snapshot). `POST /api/media_gen` merge-preserves omitted backend blocks, and the `media_gen` config handler validates/saves the full object so `export_settings` / `import_settings` round-trip media_gen settings. A legacy `config/media_gen/media_gen.json` is moved into `pool_settings.json` on first load/read and the legacy file is deleted after the migration write succeeds (`pool_settings.json` is the only media_gen settings file).

The WebUI maps keys via `POOL_SETTINGS_MAP`, hydrates on every frame (skipping the focused input), and sends only changed deltas (`update_settings`) — never overwriting persisted values with un-hydrated HTML defaults.

### 4.4 Session Persistence & Resurrection

- **Append-only JSONL logs:** Every agent's full history is persisted to disk as a superset of its in-memory working set.
- **Session recovery:** On reload, a single forward pass loads the raw JSONL log into `conversation`; `slice_history_for_llm` then derives the LLM working set on the fly (first user message + stacked compression markers + recent tail).
- **Resurrection:** Calling `call_agent(..., log_file=...)` restores a previously dismissed agent's history from disk into a fresh `AgentInstance`.
- **New Session:** Parks the current live fleet as a recoverable snapshot and starts a clean named root (never wiping prior work).
- **Import:** Restores a JSONL log (selected from `/api/sessions` or a typed full path) with `mode` in `{replace, add, new_stack}`. Missing/invalid files fail before parking the active stack.

### 4.5 Fleet Snapshots & Stack Swap

Gated by `ENABLE_STACK_SWAP` (default ON; env var overrides persisted toggle). Implemented in `agent_cascade/snapshot.py` as a single source of truth shared by REST (`/api/stacks*`), WebSocket (`stacks_*`), and Telegram (`/snapshot`, `/stack list`, `/stack swap`).

- **Single embedded state per stack:** Each stack stores its latest frozen state (`stack_state`) directly inside its root session manifest file.
- **Atomic swap with rollback:** `swap_stack` parks the active fleet (`park_active_stack`), clears the pool, and rehydrates the target (`activate_stack`). If target activation fails, the source envelope is re-activated so the pool is never left empty.
- **KV cache is best-effort:** Snapshots record KV labels/metadata for warm restore only; the JSONL log is always the source of truth, and stack code never deletes KV files. Automatic turn-end saves only capture actively streaming instances plus the finishing root.
- **Park/restore re-drive (`park_resume.py`):** Parked members carry durable `park_state`. `REISSUE` members restore `SLEEPING` and are woken by the background re-drive driver; `IDLE_PARKED` members stay quiescent. Transient Security advisors are cancelled on park and never re-driven.
- **Append-tolerant integrity:** Captured log references store byte `offset` + `prefix_sha256` over `bytes[:offset]`. Logs that only grew remain valid; truncated/rewritten/missing logs are rejected. Restores materialize a fresh log copy from the captured prefix with a `restored_from` provenance event, leaving the origin untouched.
- **Compaction retires, not quarantines:** In-place log rewrites during compression invalidate stale `stack_state` entries via `retire_snapshots_for_log`; restore simply falls open to full JSONL reload.
- **Autosave triggers:** New session, swap/import, restart, shutdown (idempotent), and root run-end. `stack_restore_on_boot` (default ON) restores the active stack on startup.
- **Dangling-call close on restore:** Unanswered `function_call` entries in the active tail of a hard-killed log are closed with a paired skipped-tool result so providers accept the resumed history.

---

## 5. Execution & Safety Mechanisms

### 5.1 Context Compression & L2 Consolidation

Keeps conversations within model context limits without deleting history (`agent_cascade/compression/`).

- **Triggers:** Automatic (approaching token budget threshold), explicit (`compress_context` tool), or manual (`/compress` command).
- **L1 marker stacking:** Under per-agent `_compression_lock`, older messages covering `compression_fraction` of tokens are summarized into a `COMPRESSION_MARKER` (skipping forward past tool-call pairs/chains so no `[Atc, F]` protocol sequence is split). The raw messages stay in the JSONL log; `slice_history_for_llm` builds `[SYS][U0][markers...][tail]`.
- **Structured summary template:** `COMPRESSION_PROMPT` and `SELF_COMPRESS_PROMPT` both embed one shared opencode-style template + rules fragment (`## Objective`, `## Requirements`, `## Decisions`, `## Work State` with `### Completed`/`### Active`/`### Blocked`, `## Next Move`, `## Relevant Files`, `## Important Context`; terse bullets, exact paths/symbols, unanswered-questions and workflow-state rules). Re-compression over an existing summary prepends that summary to the history as `EXISTING SUMMARY` reference-only context; the model summarizes only the new window and never restates, merges, or reconciles the prior summary into the output. L1 and self-compression replies that omit every template heading get one advisory template-nudge retry; after the single retry the path fails open to the freeform reply (end-marker validation still applies). Self-compression still carries no re-embedded history block.
- **Overfeeding protection:** Two-stage check (rough estimate pre-filter + actual tokenizer verification against 90% of the compressor's context window) terminates with a clear diagnostic if input cannot fit, plus a safety-net max-attempts cap.
- **Warm reuse (opt-in, `compressor_reuse.py`):** Reuses fixed-name warm Compressor/Reviewer instances for KV-cache hits, guarded by a process-level exclusive claim registry.
- **L2 hierarchical consolidation:** When markers accumulate past count or token-budget thresholds, older markers (all except the newest) are rolled up into one L2 marker preserving covered time spans and all raw message segments.
  - **Structured L2 summary template (BUG_0707):** `CONSOLIDATION_PROMPT` embeds a dedicated `consolidation_summary_template_and_rules` fragment (`## Segment Overview`, `## Timeline / Milestones`, `## Decisions & Outcomes`, `## Open Threads at End of Segment`, `## Relevant Files & References`, `## Important Context`) adapted to chronological historical roll-ups rather than current-state `Work State` / `Next Move` fields. It preserves outcomes and timeline anchors, treats structured or legacy freeform inputs uniformly, and resolves conflicts in favor of newer summaries. Replies that omit every L2 heading get one advisory template-nudge retry on the same Compressor instance (separate from the review-retry loop); nudge failure fails open to the valid freeform summary. The reviewer DROP-OK contract permits reformatting into this template and dropping superseded information; the chaptered fallback spine caption skips Markdown heading lines.
  - **Advisory integrity review:** By default, a tool-less Compressor reviewer audits the L2 summary (`[PASS]` / `[LOSS: ...]`) and retries with flagged items pinned verbatim. Fail-open — never blocks compaction.
  - **Chaptered logs (opt-in, `LOG_CHAPTERS_ENABLED`):** Turns consolidation into a chapter boundary by sealing the current JSONL log in place (`sealed: true`), starting a fresh top-level head with the post-consolidation working set, and repointing the session manifest's `active_log_path` and `chapter_log_paths`.
  - **Optional self-compression (default OFF, `self_compression_enabled`):** Same-agent L1 summarization appends the single incremental `SELF_COMPRESS_PROMPT` to the warm working view, prepending any existing summary as reference-only context (no update variant) and drives the engine's normal LLM-call path in ephemeral mode (`ephemeral=True`) to reuse the prefix cache without logging a turn. Ephemeral mode suppresses streaming-UI writes, skips pool-mutating fallback-compression and loop-recovery paths, and propagates `FallbackCompressionRequired` to the helper; the helper restores endpoint/tier/token/streaming instance state on every exit and falls back byte-for-byte to the Compressor on any failure. A reply without template headings gets one nudge turn (the prior reply plus `COMPRESSION_TEMPLATE_NUDGE` appended to the same prefix); a failed or still-freeform nudge fails open to the valid freeform summary.
- **Deferred parent-KV restore vs. proactive compression (`engine/tool_execution.py`):** After a SYNC `call_agent` batch returns the parent slot, the last child's parent-KV restore is deferred to the engine's post-batch dispatch. With self-compression ON, that restore runs BEFORE the post-tool `_proactive_compression_check` so the same-agent self-compression LLM turn hits the restored prefix instead of cold-reprocessing the full context (BUG_0778 incident: 133,597-token reprocess / 295 s). With self-compression OFF (legacy Compressor spawns a separate agent), the restore runs after the check and is skipped only on a confirmed working-set rebuild (`_proactive_compression_check` reports `bool(result) and _force_compress_count advanced and < compression_max_attempts`, not a bare usage-threshold signal); fast-fail / cooldown / overfeeding leave the deferred KV pending and it restores before the next LLM call.

### 5.2 Loop Detection & Recovery

Two complementary systems catch stuck agents early:

**Inter-turn detection** (inline in `ExecutionEngine._pre_llm_checks()`):
- **Tier 1 — Exact matcher (`exact_loop_detect.py`):** Scans recent non-SYSTEM messages newest-first for contiguous repeating periods. Triggers inline rollback (`pool/rollback.py::_rollback_instance`), injects a corrective hint, and escalates to termination after `max_auto_rollbacks`. Never removes `SYS` or the first `USER` message, and avoids splitting tool-call pairs.
- **Tier 2 — Fuzzy tool-call detector (`tool_loop_detect.py`):** Inspects trailing `(function_call, function_output)` pairs for repeated identical/error outputs or near-duplicate failing calls. Warning-first by default; escalates to rollback only when explicitly enabled.
- Both tiers are suppressed immediately after compression and reset cleanly at run/session boundaries.
- *(Note: `loop_detection.py` is a deprecated compatibility stub retained only for `LoopDetectedError` imports.)*

**Intra-generation detection** (`inner_loop_detect.py` + `two_phase_loop_detect.py`):
- Fresh detector per LLM call, fed every streaming delta in priority order: max-chars guard → repeated character-run guard → two-phase n-gram semantic loop detector (with cooldown).
- On hit, saves a debug sample, aborts the stream, and retries within budget; on exhaustion, fires a last-resort forced compression — when it runs, the retry budget resets and the attempt resumes on the compressed context (bounded to one recovery per call); a terminal error is emitted only when the compression is suppressed or the bound is spent. A separate max-output-token guard serves as an independent backstop.

### 5.3 Parallel Execution & Effort Control

- Sub-agents run concurrently via `ThreadPoolExecutor`, gated by `EndpointScheduler` per-endpoint slots.
- **Effort notch (`low` / `medium` / `high` / `ultra`):** Caps turns, nested sub-agent depth, and the budgeting gate via a single resolver (`effective_effort_level`). Nested depth caps are `low=0` (zero sub-agents — delegation rejected), `medium=3`, `high=7`, `ultra=None` (defers to `max_nesting_depth`).
- **Per-dispatch effort select (`call_agent(effort_level=...)`):** The schema exposes only the effort notch (raw `max_turns`/`token_budget` are hidden). A child may select the same or lower notch than the caller's effective effort; higher or invalid values clamp down to the caller's notch. Omitted inherits the caller's effective effort. Legacy in-flight numeric args still resolve through the old caller-clamped path for back-compat.
- **Auto-effort (opt-in, `effort_estimator.py`):** Classifies fresh `call_agent` tasks (classifier-first with deterministic heuristic fallback) to set a per-instance override clamped by the manual dial and the caller's effective notch as ceilings. An explicit `call_agent` `effort_level` wins over the estimator for that dispatch. Classifier failure falls back to a configurable safe notch (never silently down-shifting to trivial).

### 5.4 Async Tool Architecture

Long-running tools (notably `shell_cmd`) use a **Launch → Track → Notify** lifecycle (`async_shell_pkg/`):

1. **Launch:** Spawns the background process and immediately returns a unique `tool_id` (with early-completion optimization for fast commands).
2. **Track:** A daemon tracker thread captures stdout/stderr into line buffers and monitors process state.
3. **Notify:** Delivers updates through `pool.message_queues` via heartbeats, completion/error events, or manual checks.

Output uses a **position-indexed consumptive read pointer** (`last_heartbeat_sent_pos`) so every line is delivered exactly once across heartbeats, `__status`, and completion. Agents control running tasks with `__status`, `__kill`, `__heartbeat=N`, `__ctrl_c` (plus `__wait` on `shell_cmd`).

### 5.5 Halt, Pause, Resume & Stop Cancellation

Two distinct pause mechanisms exist:
- **Global pause (`pool.pause()`):** Pool-wide cooperative Event that parks agents at the tool-dispatch gate without terminating their runs.
- **Per-instance halt (`pool._halted_instances`, refcounted):**
  - *Compression-halt* (endpoint contention, e.g. `/quick`): **Suspension** — saves KV, releases slot, waits on wake Event, re-acquires slot, restores KV, and resumes the same turn in place.
  - *Manual halt*: **Terminal** for the current run (used by corruption guards, security timeouts, and stack-swap parks).

**Stop cancellation for sync shells:** Because a synchronous `shell_cmd` blocks inside `proc.wait()`, a small watcher thread polls `pool.stopped` and `pool._run_generation` and kills the process tree on Stop, returning a distinct cancellation message (never mislabeled as a timeout). Async shells survive Stop deliberately so their output stays recoverable.

### 5.6 Auto-Dismiss & Resurrection

`IdleManager` periodically removes inactive instances from memory when all conditions hold: not executing, idle past timeout (shorter for system agents like Compressor/Security), not the root orchestrator, and not halted. Dismissal clears memory and closes the UI tab, **never** deleting the JSONL log — the instance remains resurrectable via `call_agent(..., log_file=...)`.

### 5.7 Approval, Security Review & Defense-in-Depth

Sensitive tool calls are gated by `operation_manager/approval.py`:
- **Approval channels:** WebUI sends WS `approve`/`reject` messages; programmatic clients use REST `/api/approve`/`/api/reject`; Telegram receives fire-and-forget notifications with `request_id` for `/yes` / `/no` replies.
- **AFK auto-reject:** When AFK is active and Auto-Ask Security is off, approvals reject deterministically at registration so calls never hang waiting for an absent user.
- **Auto-Ask Security:** When enabled, the Security Advisor agent vets each pending call and auto-applies a verdict (no human prompt or Telegram push).
- **`--yolo` flag:** Opt-in autonomous mode; auto-approves only when Auto-Ask Security is off.

**Additional defense-in-depth:** trust-wrapping of untrusted tool output, SSRF egress guard (`utils/ssrf_guard.py`) that fail-closes and re-validates redirects, restricted-agent network denial, tool disabling after ingesting untrusted content, and read-only floors for Reviewer/Admin agents.

**Windows process-tree kill guard:** kill paths build a never-kill set (`shell_utils.build_protected_kill_pids`: this process plus ancestors of the tree root) so PID reuse cannot make a reap kill the AgentCascade server. The async tracker stops its descendant walk at protected PIDs (exclude boundary, not just an output filter) and only uses `taskkill /F /T` when the PPID map is available and shows no protected PID in the root's closure; otherwise it kills the guarded closure leaf-by-leaf with plain `/F` per PID and still reaps survivors in the second pass.

**Shell auto-approval classification (`operation_manager/shell.py`):** pure structural classifier over read-only command allow-lists, safe pipelines, and redirect targets (new file inside a writable root only). On Windows a standalone `&` outside double quotes is a cmd.exe sequential chain separator: each segment must independently pass the same classifier (unsafe tails are rejected; POSIX keeps rejecting standalone `&` as backgrounding). Conditionally-safe `curl`/`python` primaries and restricted-agent network detection both split on the same chain separators, so a safe leading segment cannot smuggle a network/unsafe tail.

### 5.8 Smart Truncation & System Notification Queues

Oversized tool results are truncated to keep budget headroom, leaving a clear truncation notice and keeping full source files re-readable.

Out-of-band notices ride per-instance in-memory queues on `AgentInstance` and are drained into the **next tool result** by `CompressionHandler._assemble_tool_result` — never injected as extra conversation turns:

| Queue | Output block | Purpose |
|-------|--------------|---------|
| `_cache_notifications` | Leading `[CACHE INFO]` | Endpoint/model cache notices |
| `_tool_warnings` | Trailing `<system-notification>` block | Truncation hints, path security, low-RAM advice, MCP unloads, memory/skill hints, context-limit warnings, endpoint-failover notices |
| `_pending_notifications` | After notifications | Compression outcomes |

The same fenced `<system-notification>` wrapper is used at `call_agent` delivery time to report external steering of a child (see 4.2); that notice rides the child result text rather than an instance queue so it reaches the parent on both sync and async result paths.

Assembly ensures notifications are never lost to tool-body truncation and are persisted in the conversation/JSONL/UI. Undrained entries stay queued for the next drain (tool result or session-load first user message); the opt-in end-of-run flush (`AGENT_CASCADE_MEMORY_HINT_SURFACE_ON_TEXT_TURN=1`) additionally persists them as a SYSTEM-role note when no tool call follows. Stale context-limit warnings are purged after compression drops usage back below threshold.

### 5.9 Media Auto-Captioning (Omni-Multimodal)

Allows text-only endpoints to understand image, audio, and video attachments (`api_router_pkg/router.py`). Controlled by `image_caption_mode` (`auto`, `always`, `off`). In `auto` mode, uncaptioned media is routed to the configured omni caption endpoint (`agent_priorities['caption']`) only when the active endpoint lacks that modality's capability — skipping early with zero model swaps or KV churn when not needed.

### 5.10 AFK Idle Oversight (`AFK_Admin`)

When `afk_enabled=True` and `afk_mode='admin'`, an idle supervisor triggers a session-continuing `AFK_Admin` child (`child_runner.py`) on a cooldown timer (guarded by a self-expiring in-flight lease). The Admin reviews session logs and telemetry, walks a maintenance priority ladder, and returns a single `[TASK]...[END]` block queued to the root to keep productive work moving while the user is away. Warm instance reuse preserves memory of already-dispatched items. (`afk_mode='basic'` simply posts a configured nudge message.)

### 5.11 Grep Search & Scope Filtering

`operation_manager/grep.py` pairs a **ripgrep (`--json`) fast path** with a **pure-Python fallback** sharing identical ignore and output semantics (`grep_ignore.py`). A single argv builder feeds line search, count mode, and zero-match `--no-ignore` probes. `IgnoreResolver` caches parsed specs, applies repo-gated `.gitignore` / unconditional `.ignore`/`.rgignore`, and caches `git ls-files -z` per repo root for tracked-file exemptions. `_sanitize_glob_pattern` rejects unusable `include`/`exclude` globs loudly instead of returning a silent false-zero: path-prefixed globs (use `path`), and brace alternation such as `*.{cpp,h}` (use comma-separated globs `*.cpp,*.h`).

---

## 6. Knowledge, Memory & Extensibility

### 6.1 Memory-Hint System

Best-effort, non-blocking background subsystem (`agent_cascade/memory_hint/`) that reminds agents to re-read relevant project lessons (`.agent_lessons/*.md`) and optionally suggests unloaded skills.

```
Turn boundary (engine/core.py)
  ──► MemoryHintManager.submit()          (non-blocking, most-recent-wins, TTL-guarded)
        ──► daemon worker thread
              ├── Memory pipeline:  TF-IDF cosine + self-calibrating EWMA floor, gap & noise gate
              └── Skill pipeline:   independent keyword-fraction adaptive 3-gate + precision re-rank
        ──► combined [MEMORY HINT] string ──► _tool_warnings queue (drained on next tool result)
```

- **Separate scales:** Memory cosine similarity and skill keyword-fraction are never mixed; each pipeline has independent locks, cooldowns, and failure isolation.
- **Vault discovery (`vault.py`):** Scans `.agent_lessons/` under the base dir and extra work folders with mtime-cached incremental rebuilds. Records which vault root each lesson came from so hint paths stay accurate.
- **Read tracking:** Reading a lesson marks it in `_memories_read` (never re-hinted this session) and updates the `memory_stats.json` sidecar.
- **Skill hints & attribution:** The skill sub-pipeline renders only the single top-scoring skill (`Suggested skill: <name>`); the remaining Gate-4 survivors are dropped from the hint. Cooldown, per-session hint counts, the durable `hints` ledger, auto-load, and hint telemetry (`hint_posted` / `hinted_this_session`) are booked for that rendered skill only.
- **Hint telemetry:** `TelemetryCollector.record_hint` emits `hint_posted` events and session counters (`total_hints_posted`, `hint_*_entries`, `total_hint_chars`, `hinted_this_session`, `hint_loaded`); `record_memory_actioned` emits `memory_actioned` on the first read of a hinted lesson.
- **No USER-message injection:** Hints ride `_tool_warnings` to preserve KV-cache prefixes and turn structure.

### 6.2 Skill System

Lifecycle manager for reusable, cross-project procedures (`SKILL.md` with YAML frontmatter + markdown body) in `agent_cascade/skills/`.

- **Skills vs. memories:** Skills are cross-project *procedures* ("how to do X"); `.agent_lessons/*.md` memories are project-specific *facts* ("what happened with Y").
- **Discovery & loading:** Discovered from global (`agents/global/skills/`), per-agent (`agents/*/skills/`), and user (`workspace/skills/`) roots, with pending upgrade candidates taking highest priority. Exposed via `scan_skills`, `load_skill`, and count-based auto-load (via the hint pipeline).
- **Evolution (`propose_skill`):** New skills start unrated inside a protected window; updates land as live-serving candidates under `agents/global/candidates/` and are promoted or discarded against the incumbent by rating comparison. Deadline expiry never promotes a candidate trailing its incumbent, honors `CANDIDATE_EXPIRY_POLICY` (`promote` | `discard`) when unrated, and records `aged_out_*` counters separately from rating-gate `promotions`/`discards`. Reflection uses a 4-outcome anchored rubric (`helped` / `redundant` / `stale` / `harmful`), and validator emits an advisory warning for project-/ticket-specific global skill names.
- **Invalidation, rebalance & archival (`rebalance_active_skills`, `archive_cold_skills`):** Background startup pass powered by pure scoring (`skills/scoring.py`: usage, shrinkage quality, load-waste, recency, and hint non-conversion via `SKILL_HINT_USELESS_MIN`). Classifies skills as `BAD`, `PROTECTED`, `USEFUL`, `USELESS`, or `UNPROVEN`, and evicts via an OR-composed absolute gate + value-driven target count (`round(K × n_valuable)` bounded by min/max eviction caps). When the task-aware cache is active, rebalance caps re-enables at the cache target and clears stale `inactive_reason` markers. Opt-in `archive_cold_skills` (`SKILL_ARCHIVE_COLD_DAYS`) reversibly moves stale zero-use or high-hint/zero-load skills to `agents/global/skills/INACTIVE/` while keeping metrics intact.
- **Durable metrics (`agents/global/skills-metrics.json`):** Cross-restart store of loads, `agent_selected_loads`, hints, status, activity turn clock, per-version ratings, and evolution counters (`promotions`, `discards`, `aged_out_promotions`, `aged_out_discards`), written atomically via unique temp siblings + `os.replace`. Redirected to a temp file in tests via `AGENT_CASCADE_SKILLS_METRICS_FILE`.
- **Precision demotion & selector isolation:** Hint ordering softly re-ranks heavily hinted, rarely loaded skills down without burying rare-but-correct ones (`SKILL_CONVERSION_METRIC` enabled by default). Hot/background callers (`MemoryHintManager`, `prefetch_for_task`, `SkillAdvisor` pre-filter, `propose_skill` overlap check) use pure keyword matching directly; `ApiSelector` adds per-endpoint exponential backoff on HTTP 429/5xx/timeouts.
- **Task-aware skill cache:** Default-on speculative prefetch (`SKILL_CACHE_PREFETCH_TOP_K=3`, gated on `SKILL_CACHE_PREFETCH_MIN_SCORE` and spam-hint veto) and probation-priority eviction at non-transient task boundaries and idle ticks (always-protected meta-skills and pending candidates exempted; advisor loads refresh `last_load_turn`; incremental in-memory registry refresh via `_servable_index`). Telemetry lives under `/api/telemetry::skill_cache`, `hints.skill_table` (incl. `deliberate_action_rate`), `evolution`, and structured `skill_evolution` JSONL events.

### 6.3 Tool System, Validation Gate & Deferred MCP Discovery

Tools fall into two classes:
- **Core tools** — always offered in `functions=`, except a small opt-in subset (`dna.DEFERRED_TOOLS`) that is deferred alongside MCP tools.
- **MCP tools** — from connected Model Context Protocol servers, **deferred** by default to avoid bloating every prompt with unused schemas.

**Argument dispatch gate (`ToolDispatcher._validate_tool_args`):** Before executing any tool, arguments are normalized (`pre_validate_args`) and schema-validated. Malformed calls fail fast with a self-diagnosing `ToolArgumentValidationError` before any side effect occurs.

**`tool_search`:**
- *Search mode* (`query` non-empty): BM25-ranks deferred tools and unlocks top matches into the instance's append-only discovered set (persisted via a trailing JSON envelope re-derived on reload).
- *Catalog mode* (`query` empty): read-only listing of enabled deferred tools grouped by server (plus `core`).
- *Optional post-compression unload:* Opt-in flag marks still-loaded deferred MCP tools on every successful L1 compression, unmarks on use, and drops only tools still marked at the next compression (tools named in the summary are exempt while named), logging an announcement marker.

**KV-cache trade-off:** Because `functions=` sits inside the prefix-based KV cache, each unlock causes a one-time full prefill on the next call. Deferral saves tokens on every call, so prefer unlocking needed tools together rather than one at a time.

**Lazy MCP connect (default ON):** Boot parks every enabled server with **stub tool objects** loaded from `config/mcp_tools_cache.json` (connecting zero servers at startup; cold caches populate off-thread). First use triggers single-flight connect via `tool_search` pre-warm or the dispatcher pre-flight backstop (mandatory for reloaded sessions). Disabling every tool of a server suppresses/disconnects it automatically.

### 6.4 External CLI Agents (`call_cli_agent`)

Runs external AI coding CLIs (`claude_code`, `opencode`, `antigravity`/`agy`, `copilot`) as isolated one-shot Docker containers (`engine/cli_agent_runner.py`, adapters in `engine/cli_agent_adapters/`, async tracker in `async_shell_pkg/cli_agent_tracker.py`).

- **Auth models:** `api_key` harnesses inject a single env var read from `secrets.json` (never broadcast); `oauth` harnesses (e.g. `antigravity`) mount a named Docker volume populated via a one-time interactive `docker run -it` login (`engine/cli_agent_oauth.py`) and TTL-cached volume probe.
- **Containment:** Docker enforces `--cap-drop=ALL`, `--security-opt=no-new-privileges`, resource limits, and mounts only the target workspace RW (plus validated optional `extra_paths` at `/extra_1`, `/extra_2`, …).
- **Rate limiting:** Process-global per-harness start-slot spacing immediately before spawn prevents provider account bans from automated bursts.
- **Status:** `cli_agent_status()` reports enablement, auth, image presence, quota, model, and rate-limit wait without spawning containers.

### 6.5 Log & Knowledge Index (FTS5)

Opt-in SQLite FTS5 full-text index (`agent_cascade/log_index/`, default OFF) stored at `<session_log_dir>/log_index.db`.

- `indexer.py` — incremental indexing (inode-gated append fast path; full rescan on compaction/replace) into two FTS5 tables: `log_entries` and `knowledge_entries`, with explicit monotonic rowids and per-file ranges for fast deletes.
- `search.py` — `search_logs()`, `search_knowledge()`, and round-robin interleaved `search_all()`, pushing column filters into FTS5 `MATCH` without polluting BM25 scoring.
- Exposed via the `read_logs` tool (`search` + `source` params) and `GET /api/logs/search`.

---

## 7. UI, Isolation & Diagnostics

### 7.1 WebUI Architecture

The browser bundle (`web_ui/`) renders all agent instances uniformly with no special-case "main" vs. "sub" logic:

- Receives a flat `instances` map with `parent_instance` pointers.
- Builds the tab tree client-side via BFS (depth 0 = root tab, depth 1+ = nested sub-agent tabs).
- Displays live indicators for active/running, halted, queued messages, waiting on slot, and auto-dismissal.
- Renders the **Sessions panel** (`#sessionsList`, `#activeSessionCard`, New Session modal, Import modal) from `/api/stacks` and `stacks_result` when stack swap is enabled.
- JS files in `web_ui/` and `tests/` follow **2-space indentation** (enforced by `.editorconfig`, pre-commit, and `tests/test_js_indentation.py`); Python follows **4-space PEP 8**.

### 7.2 Parallel Instance Separation & Directory Overrides

Multiple Agent Cascade processes can share one machine without colliding via `--instance-id <name>` (or `AGENT_CASCADE_INSTANCE_ID`), managed in `agent_cascade/instance_id.py`. When set, console logs, `pool_settings`, `api_endpoints`, telemetry dirs, FTS5 index, and agent log filenames are all suffixed/scoped by `<id>`. Leaving it unset preserves legacy unsuffixed paths.

Three env overrides further relocate runtime trees for per-run isolation:
- `AGENT_CASCADE_CONFIG_DIR` — config directory (`settings.resolve_config_dir()`)
- `AGENT_CASCADE_LOG_DIR` — console log directory
- `AGENT_CASCADE_DEFAULT_WORKSPACE` — default workspace (session JSONL logs, `pool_settings`)

### 7.3 Crash Forensics Capture

Capture-only diagnostic layer (`agent_cascade/crash_forensics.py`) writing flush-per-write `[FOR]` lines to `logs/crash_forensic.log`. It is not a supervisor and never alters control flow. Captures:
1. ENTER/COMPLETE bracket markers around blocking KV state-load and slot-yield restore operations.
2. `threading.excepthook` unhandled worker exceptions.
3. `atexit` clean-exit markers.
4. `faulthandler` all-thread dumps on fatal signals.
5. Windows native unhandled-exception filter (`SetUnhandledExceptionFilter`) with optional minidump.

On SIGINT, it dumps all thread stacks before graceful shutdown. Hard OS kills (`taskkill /F` / power loss) cannot run user code; for those, the last unmatched `_ENTER` bracket pinpoints where the process died.

### 7.4 Behavioral Anomaly Monitor (Sidecar)

Optional, zero-LLM passive observer (`agent_cascade/monitor/`, default OFF) using stdlib regex/set/sliding-window heuristics over recent turns to detect four anomalies: `SEMANTIC_LOOP`, `GOAL_DRIFT`, `HALLUCINATION`, and `STUCK`. Emits confidence-tiered intervention signals (`warn`, `pause_and_redirect`, `terminate_and_escalate`) without modifying agent execution directly.

---

## 8. Repository Map

| Area | Package / Primary Files (`agent_cascade/` unless noted) |
|------|-------------------------------------------------------|
| Entry points | `start_api_server.py`, `start_multi_agent.py`, `shared_init.py` |
| Pool & lifecycle | `pool/` (`core.py`, `parallel_manager.py`, `idle_manager.py`, `logger_mgr.py`, `slots.py`, `lifecycle.py`, `session_io.py`, `config_persist.py`, `rollback.py`, `conversation_map.py`), facade `agent_pool.py` |
| Execution engine | `engine/` (`core.py`, `run_loop.py`, `turn_setup.py`, `llm_call.py`, `response_pipeline.py`, `tool_execution.py`, `slot_lifecycle.py`, `compression_exec.py`, `system_prompt.py`, `auto_skill.py`), facade `execution_engine.py` |
| Agents & templates | `agent.py`, `agent_instance.py`, `agent_factory.py`, `agents/` (`fncall_agent.py`, `assistant.py`, …), `prompts/dna.py`, `soul_loader.py` |
| API server & WS | `api_server.py`, `ws_handlers.py`, `ws_helpers.py`, `config_handlers.py`, `stream_publisher.py`, `runtime_state.py` |
| Security & auth | `auth.py`, `audit.py`, `security_handler.py`, `operation_manager/approval.py`, `operation_manager/path_security.py`, `utils/ssrf_guard.py` |
| LLM router & scheduling | `api_router_pkg/` (`router.py`, `scheduler.py`, `endpoints.py`, `fleet_limiter.py`, `breaker_gate.py`, `helpers.py`), facade `api_router.py`, `slot_yield_utils.py` |
| Settings | `settings.py`, `settings_registry.py`, `settings_delta.py`, `instance_id.py` |
| Compression | `compression/` (`core.py`, `agent_invoker.py`, `handler.py`, `helpers.py`), `compressor_reuse.py` |
| Snapshots & stack swap | `snapshot.py`, `session_file.py`, `session_caption.py`, `session_state_store.py`, `park_resume.py`, `state_ops.py` |
| Loop detection | `exact_loop_detect.py`, `tool_loop_detect.py`, `inner_loop_detect.py`, `two_phase_loop_detect.py` (`loop_detection.py` is deprecated stub) |
| Tools & operations | `tool_dispatcher.py`, `tools/`, `operation_manager/` (`grep.py`, `grep_ignore.py`, `approval.py`, `path_security.py`, …), `async_tools.py`, `async_shell_pkg/` |
| External CLI agents | `engine/cli_agent_runner.py`, `engine/cli_agent_oauth.py`, `engine/cli_agent_adapters/`, `async_shell_pkg/cli_agent_tracker.py` |
| Memory & skills | `memory_hint/` (`manager.py`, `matcher.py`, `vault.py`, `stats.py`), `skills/` (`manager.py`, `scoring.py`, `matcher.py`, `advisor.py`, `parser.py`), `agents/global/skills-metrics.json` |
| Indexing & monitoring | `log_index/` (`indexer.py`, `search.py`), `monitor/`, `crash_forensics.py`, `telemetry.py` |
| Oversight & effort | `child_runner.py`, `steering_provenance.py`, `advisor_runner.py`, `effort_estimator.py`, `lifecycle_manager.py` |
| Clients & UI | `web_ui/`, `telegram_bridge/` |
| Config | `config/` (`mcp_servers.json`, `api_endpoints*.json`, `pool_settings*.json`, `session_state*.json`) |
