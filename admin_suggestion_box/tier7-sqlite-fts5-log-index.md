# Tier-7: SQLite FTS5 Log Index + `search_logs` Tool

**Status:** OPEN — not started
**Filed:** 2026-11-30
**Priority:** Medium (quality-of-life; grep is adequate for current log volume)
**Blast radius:** Moderate — new module, new setting, new REST endpoint, new agent tool

## Summary

Build a SQLite FTS5 full-text search index over agent log JSONL files, exposed via:
1. A REST endpoint (`GET /api/logs/search`)
2. An agent tool (`search_logs`) for cross-session full-text search

## Motivation

- Agent logs are JSONL files (hundreds of KB to MB each). Searching across many sessions requires scanning raw files — slow at scale.
- FTS5 (built into SQLite, no new dependency) provides an inverted index: O(log n) search vs O(n) grep.
- Supports boolean queries (AND/OR/NOT), phrase matching, relevance ranking, and built-in snippets.
- Pays off when you have hundreds of sessions across multiple instances.

## Design

### Module: `agent_cascade/log_index/`
- `__init__.py` — public API
- `indexer.py` — scan JSONL files, build/incremental-update the FTS5 index
  - Index columns: `instance_name`, `timestamp`, `role`, `content`, `reasoning_content`
  - Index file: `logs/log_index.db` (workspace-scoped, respects `AGENT_CASCADE_INSTANCE_ID`)
  - Incremental: track file mtime + line count; only re-index changed/new files
- `search.py` — query API (FTS5 MATCH syntax, ranking, snippets)
- `tool.py` — `search_logs` agent tool definition (wraps `search.py`)

### Setting: `enable_log_index: bool = False`
- Add to `PoolSettings` dataclass
- Add to `POOL_SETTINGS_KEYS` in `config_handlers.py`
- Register config handler
- When enabled: build index on boot, incrementally update on new log writes
- When disabled (default): no index file created, no overhead

### REST Endpoint: `GET /api/logs/search`
- Params: `q` (FTS5 query string), `instance` (optional filter), `role` (optional filter), `limit` (default 20)
- Returns: JSON array of `{instance_name, timestamp, role, snippet, score}`

### Agent Tool: extend `read_logs` with a `search` mode
- Add a `search` param (string) to the existing `read_logs` tool
- When `search` is provided (and `enable_log_index=True`), run an FTS5 query against the index instead of reading a single file
- Params: `search` (FTS5 query string), `instance` (optional filter), `role` (optional filter), `limit` (int, default 20)
- Returns: formatted text with matched entries + snippets (same output style as existing `read_logs` simple mode)
- When `search` is omitted, behavior is unchanged (existing file-reading mode)
- Available to all agent classes (read-only, no security concern)

## Key Facts (from research)

- Log dir: `make_instance_dir(str(Path(DEFAULT_WORKSPACE) / "logs"))` — respects instance isolation
- JSONL taxonomy: line 1 = `{"metadata": {...}}` wrapper; lines 2+ = message dicts with `role`/`content`/`reasoning_content`/`timestamp`/`extra`
- No write hook on `AgentInstanceLogger` — indexer scans from disk (non-invasive)
- `sqlite3` is stdlib (no new dependency in requirements.txt)
- FTS5 availability: verify at runtime with `CREATE VIRTUAL TABLE ... USING fts5` (memory DB probe)
- Session logs are workspace-scoped (see `.agent_lessons/session-logs-are-workspace-scoped.md`)

## Acceptance Criteria

- [ ] Index builds correctly from existing JSONL files
- [ ] Incremental update detects new/changed files (mtime + line count)
- [ ] FTS5 search returns ranked results with snippets
- [ ] REST endpoint returns JSON
- [ ] `read_logs` with `search` param returns ranked FTS5 results with snippets
- [ ] `read_logs` without `search` param behaves exactly as before (backwards compatible)
- [ ] `enable_log_index=False` (default) → zero overhead, no index file, `search` param returns a helpful "index disabled" message
- [ ] Instance isolation respected (`AGENT_CASCADE_INSTANCE_ID`)
- [ ] Scoped tests pass (99/101 baseline)
- [ ] New tests for indexer + search + tool

## Open Questions

- Index refresh strategy: on-boot only? Periodic? On-demand (REST trigger)?
- Should the index include `extra` field content (function_call details, etc.)?
- Max index size cap? (Prevent unbounded growth with very long sessions)
- Should `search_logs` be available to all classes or restricted?
