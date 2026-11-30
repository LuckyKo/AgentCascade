# Tier-7 Implementation Plan — SQLite FTS5 Log Index

Source spec: `admin_suggestion_box/tier7-sqlite-fts5-log-index.md`
Recon: `.agent_lessons/log-jsonl-write-path-and-path-resolution.md`

## Recon corrections (read before coding)

The lessons note predates the settings refactor. Current truth:

- `PoolSettings` lives in `agent_cascade/agent_instance.py:957` (NOT `settings.py`).
- `POOL_SETTINGS_KEYS` is now **derived** in `agent_cascade/settings_registry.py:474`
  from `_POOL_KEYS` (`:61`). Do not edit `config_handlers.py`'s key list (it only
  re-exports). Add the key to `_POOL_KEYS`, then bump `_POOL_SETTINGS_KEY_COUNT`
  (`settings_registry.py:553`, currently `118` -> `119`). The dataclass default is
  auto-picked up by `_POOL_FIELD_DEFAULTS`.
- Use `agent_cascade.instance_id.get_session_log_dir(agent_pool)` for the instance-aware
  log dir (it wraps `make_instance_dir`); endpoints already do this at
  `api_server.py:2636`.
- Index from disk, never hook the logger (`AgentInstanceLogger._append_line` has no hook).
- `read_logs` schema lives in `agent_cascade/prompts/dna.py:796`; class in
  `agent_cascade/tools/custom/read_logs.py`.
- Memory vault discovery is `memory_hint/vault.py:74 discover_vaults(operation_manager)`
  (keys on OperationManager `base_dir` + `extra_work_folders_ro`/`rw`). **Reuse it** —
  do not reimplement vault scanning.
- Skill root is `agents/global/skills/` resolved by `skills/manager.py` (~`:2843`).

## Files to create

### `agent_cascade/log_index/__init__.py`
Public surface only:
```python
from .indexer import index_path_for, update_index, is_fts5_available, LogIndexer
from .search import search_logs, SearchHit, SearchError, INDEX_DISABLED_MSG
```

### `agent_cascade/log_index/indexer.py`
```python
DEFAULT_DB_NAME = 'log_index.db'
def is_fts5_available() -> bool            # cached probe: connect(':memory:'), CREATE VIRTUAL TABLE t USING fts5(x)
def index_path_for(log_dir: Path) -> Path  # log_dir / DEFAULT_DB_NAME
def update_index(log_dir: Path, *, full: bool = False,
                vault_roots: list[Path] | None = None,
                skill_root: Path | None = None) -> dict[str, int]
                                            # {'indexed': n, 'skipped': n, 'rescanned': n, 'errors': n,
                                            #  'knowledge_indexed': n, 'knowledge_skipped': n}
class LogIndexer:                           # holds db_path; thread-safe per-call sqlite connections
    def __init__(self, log_dir: Path, vault_roots: list[Path] | None = None,
                 skill_root: Path | None = None): ...
    def update(self, *, full: bool = False) -> dict[str, int]: ...
```

**Caller responsibility:** The call site (REST endpoint / `read_logs._run_search`)
builds `vault_roots` via `discover_vaults(agent_pool.operation_manager)`
(`memory_hint/vault.py:74`) and `skill_root` via the skill manager's resolved
`agents/global/skills/` path. The indexer does NOT discover vaults itself.

DDL (regular, NOT contentless, so DELETE works):
```sql
-- Log entries (JSONL)
CREATE VIRTUAL TABLE IF NOT EXISTS log_entries USING fts5(
  instance_name, timestamp, role, content, reasoning_content,
  file_path UNINDEXED, line_no UNINDEXED, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS log_index_meta(
  file_path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER,
  inode INTEGER, indexed_lines INTEGER);
  -- indexed_lines = PHYSICAL lines consumed (including skipped blank/marker lines).
  -- Used as a cursor: on append, skip this many physical lines from the start.

-- Knowledge entries (memories + skills)
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_entries USING fts5(
  name, type, description, content,
  path UNINDEXED, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS knowledge_meta(
  path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER);
```

Log scan algorithm (per `log_dir/*.jsonl`):
1. `stat()`; compare `(mtime_ns, size, inode)` to `log_index_meta`. All equal -> skip file.
2. If file **grew** (`size > old.size` and `inode == old.inode`): read whole file,
   skip first `indexed_lines` **physical lines** (the cursor includes blank/marker
   lines that were skipped during original indexing), index the rest; update
   `indexed_lines` to the new total physical line count.
3. Else (shrunk / inode changed / first sight / `full`): `DELETE FROM log_entries WHERE
   file_path=?`; re-index all lines; reset meta row (including new inode).
   This handles compaction (`rewrite_log_with_history` does atomic temp+`os.replace`,
   producing a new inode) correctly.
4. Parse each physical line 1-based. Skip blank / non-JSON lines. Skip
   `{'metadata': ...}` wrapper and lines with a top-level `'event'` key (markers).
   Index dict lines with `role`/`content`/`reasoning_content`; `instance_name` from the
   metadata wrapper (`metadata.instance_name`), fallback `Path(file_path).stem`;
   `timestamp` from the line.
5. Batch inserts in one transaction; `PRAGMA busy_timeout=5000`.
Knowledge scan algorithm (memories + skills):
- **Memory vaults:** Scan each path in `vault_roots` for `*.md` files.
  `vault_roots` is built by the caller via `discover_vaults(operation_manager)`
  (`memory_hint/vault.py:74`) — it returns a list of `.agent_lessons/` directories
  across the base workspace + extra work folders. The indexer does NOT discover
  vaults itself.
  - `name` = filename stem (without `.md`)
  - `type` = `'memory'`
  - `description` = first non-empty line after `#` header (or frontmatter `description:` if present)
  - `content` = full file text
  - `path` = absolute path
- **Skills:** Scan `skill_root/*/SKILL.md`. `skill_root` is the resolved
  `agents/global/skills/` directory (passed by the caller from the skill manager).
  - `name` = directory name (skill name)
  - `type` = `'skill'`
  - `description` = frontmatter `description:` field
  - `content` = full file text
  - `path` = absolute path
- If `vault_roots` is None/empty, skip memory scanning. If `skill_root` is None
  or the dir doesn't exist, skip skill scanning.
- Incremental: same `(mtime_ns, size)` stat pattern via `knowledge_meta`.
- On `full` or file change: `DELETE FROM knowledge_entries WHERE path=?`; re-insert.
- Batch inserts in one transaction.

### `agent_cascade/log_index/search.py`
```python
INDEX_DISABLED_MSG = ('Log index disabled (enable_log_index=False). '
                     'Set enable_log_index=true in pool_settings.json, then retry.')
class SearchError(Exception): ...
@dataclass(frozen=True)
class SearchHit:
    source: str              # 'log' | 'memory' | 'skill'
    name: str               # instance_name (log) / skill-or-memory name
    file_path: str
    line_no: int            # 0 for knowledge entries
    timestamp: str          # empty for knowledge entries
    role: str               # empty for knowledge entries
    snippet: str
    score: float            # bm25 (lower = better); expose as-is
def search_logs(db_path: Path, query: str, *, instance=None, role=None,
                limit: int = 20) -> list[SearchHit]
def search_knowledge(db_path: Path, query: str, *, source: str | None = None,
                    limit: int = 20) -> list[SearchHit]
                    # source: 'memory' | 'skill' | None (both)
def search_all(db_path: Path, query: str, *, source: str | None = None,
              instance=None, role=None, limit: int = 20) -> list[SearchHit]
                    # unified entry point; source=None searches logs+knowledge
```
Log query: `SELECT ..., bm25(log_entries) AS score,
snippet(log_entries, 3, '[', ']', ' … ', 16) FROM log_entries
WHERE log_entries MATCH ? [AND instance_name=?] [AND role=?]
ORDER BY score LIMIT ?`.

Knowledge query: `SELECT name, type, path, bm25(knowledge_entries) AS score,
snippet(knowledge_entries, 3, '[', ']', ' … ', 16) FROM knowledge_entries
WHERE knowledge_entries MATCH ? [AND type=?] ORDER BY score LIMIT ?`.

`search_all` runs both queries independently, then merges by **within-source rank**
(round-robin: log rank 1, knowledge rank 1, log rank 2, knowledge rank 2, …)
because bm25 scores across two independent FTS tables are not comparable.
Guard empty `query`; catch `sqlite3.OperationalError` (bad MATCH syntax) ->
`SearchError` with the FTS5 parser message. Clamp limit (1..200).
If FTS5 unavailable -> `SearchError`.

## Files to modify

### `agent_cascade/agent_instance.py` (~`:1101`, PoolSettings)
```python
enable_log_index: bool = False  # Build/query the FTS5 log index; 0/False = off (zero overhead)
```

### `agent_cascade/settings_registry.py`
- Add `'enable_log_index'` to `_POOL_KEYS` (keep alphabetical style).
- Bump `_POOL_SETTINGS_KEY_COUNT` from `118` to `119`.
- No `_SEED_DEFAULTS` entry needed (dataclass default is used).

### `agent_cascade/config_handlers.py`
```python
@register_config_handler('enable_log_index')
def _handle_enable_log_index(ui_cfg, agent_pool, agents) -> None:
    if agent_pool is not None and hasattr(agent_pool, 'settings'):
        agent_pool.settings.enable_log_index = bool(ui_cfg.get('enable_log_index', False))
```
Pure settings gate (read lazily on each search). No boot hook required; first search
does an incremental `update_index()`.

### `agent_cascade/tools/custom/read_logs.py` — add `search` mode
- Add params (schema below): `search`, `instance`, `role`, `limit`, `source`.
- `required=['log_file']` -> `required=[]`.
- **Critical:** Change `read_logs.py:428` from `log_file = params['log_file']` to
  `log_file = params.get('log_file', '')` — the existing empty-string guard at
  `:447–448` already produces the preserved error text. Without this, a
  search-only call (no `log_file`) raises `KeyError` before reaching the search branch.
- Place the search short-circuit **above** the `log_file` extraction:
  ```python
  search = (params.get('search') or '').strip()
  if search:
      return self._run_search(search, params)
  log_file = params.get('log_file', '')
  # ... existing empty-string guard ...
  ```
- `_run_search`: flag via `getattr(getattr(self.agent_pool, 'settings', None),
  'enable_log_index', False)`; if off -> `INDEX_DISABLED_MSG`. Resolve dir via
  `get_session_log_dir(self.agent_pool)`; build `vault_roots` via
  `discover_vaults(self.agent_pool.operation_manager)` and `skill_root` from the
  skill manager; call `update_index(log_dir, vault_roots=..., skill_root=...)`;
  then `search_all(index_path_for(log_dir), search, source=..., instance=...,
  role=..., limit=...)` (source from `params.get('source')`).
  Format: header `OK: Search '<q>' hits N` + fenced block, one line per hit:
  `[source] name timestamp ROLE file:line` then indented snippet.
  Catch `SearchError`/`ImportError` -> actionable error string.
- Keep all existing code paths byte-identical when `search` is absent.

### `agent_cascade/prompts/dna.py` (`TOOL_METADATA['read_logs']`, `:796`)
Add parameter docs: `search` (FTS5 query; enables index mode, `log_file` optional),
`instance`, `role`, `limit` (default 20), `source` (`'log'` | `'memory'` | `'skill'` |
omit for all). Update `description` to mention search mode.

### `agent_cascade/api_server.py` — REST endpoint
Place after `api_list_sessions` (after `:2644`):
```python
@app.get('/api/logs/search')
async def api_search_logs(q: str = '', instance: str = None,
                          role: str = None, source: str = None,
                          limit: int = 20):
```
- Guard `getattr(agent_pool.settings, 'enable_log_index', False)` -> 409 JSON
  `{'error': INDEX_DISABLED_MSG}`.
- Resolve `log_dir = get_session_log_dir(agent_pool)`; build `vault_roots` via
  `discover_vaults(agent_pool.operation_manager)` and `skill_root` from the skill
  manager; offload `update_index(log_dir, vault_roots=..., skill_root=...)` +
  `search_all` via `asyncio.to_thread`.
- `source` param: `'log'` | `'memory'` | `'skill'` | `None` (all).
- Return `{'hits': [asdict(h) for h in hits], 'count': len(hits)}`; map `SearchError`
  to 400, FTS unavailable to 503.

## Test strategy (all use `tmp_path`, no production config)

- `tests/test_log_index.py`: write JSONL (metadata line, event marker, malformed line,
  user/assistant/tool entries); assert `update_index` counts and FTS matches; second
  call with no changes -> `indexed==0`; append one line -> only 1 indexed; truncate/
  replace file (new inode) -> rescanned; boolean/phrase queries; `instance`/`role`
  filters; snippet contains match; bm25 ordering.
  - **Mixed-content append test:** pre-append content contains blank + metadata +
    event-marker lines; assert `indexed_lines` cursor (physical lines consumed)
    produces no double- or under-indexing.
- `tests/test_knowledge_index.py`: write temp `.agent_lessons/test-memory.md` and
  `agents/global/skills/test-skill/SKILL.md` in a temp tree; pass explicit
  `vault_roots=[tmp/.agent_lessons]` and `skill_root=tmp/agents/global/skills` to
  `update_index`; assert `knowledge_entries` populated; `type` column correct;
  `search_knowledge` with `source='memory'` / `source='skill'` / `None` (both) returns
  correct hits; incremental (no re-index on unchanged files); `search_all` interleaves
  by within-source rank; `source='skill'` when skill dir is absent -> `[]` (no crash).
- `tests/test_read_logs_search.py`: `ReadLogs(agent_pool=pool)` with fake
  `pool.settings.enable_log_index=True` and a temp log dir; `search` without `log_file`
  returns hits (no `KeyError`); `source='memory'` returns only knowledge hits; flag
  False returns `INDEX_DISABLED_MSG`; no `search` path unchanged (reuse existing
  `test_read_logs_filter.py` helpers).
- `tests/test_enable_log_index_wiring.py`: key in `_POOL_KEYS`, `POOL_SETTINGS_KEYS`,
  `SETTINGS_REGISTRY`; default is `False`; handler registered in `CONFIG_HANDLERS`;
  `validate_registry()` passes with bumped count.
- `tests/test_api_logs_search.py`: build a minimal app/pool with temp workspace; 409
  when disabled; JSON hits shape when enabled; `source` param filters correctly;
  bad FTS5 MATCH syntax -> 400 (own pool, not the shared `test_app`).
- **Edge cases:** empty `query` guard (returns empty, no crash); `limit` clamping at
  both ends (1 and 200); FTS5 probe skips gracefully if the interpreter lacks FTS5.

## Implementation order

1. `agent_cascade/log_index/indexer.py` (DDL for both tables incl. `inode` column,
   log scan with inode-gated fast-path, knowledge scan using `vault_roots`/`skill_root`
   params, incremental, probe).
2. `agent_cascade/log_index/search.py` (search_logs, search_knowledge, search_all with
   within-source-rank interleave), then `__init__.py`.
3. `tests/test_log_index.py` + `tests/test_knowledge_index.py` — green before touching
   settings.
4. Wire `enable_log_index`: `agent_instance.py` field -> `settings_registry.py`
   (`_POOL_KEYS` + count `119`) -> `config_handlers.py` handler.
5. `tests/test_enable_log_index_wiring.py`.
6. Extend `read_logs.py` (fix `params['log_file']` -> `params.get`, search branch
   above it, thread `vault_roots`/`skill_root`) + `dna.py` (add `source` param); add
   `tests/test_read_logs_search.py`; re-run existing `test_read_logs_*.py` for
   backwards compatibility.
7. Add `api_server.py` endpoint (with `source` param, thread `vault_roots`/`skill_root`
   via `discover_vaults`); `tests/test_api_logs_search.py`.
8. Update `docs/SYSTEM_DOCS.md` (new subsystem + TOC entry).
9. Bump `agent_cascade/__init__.py` `__version__` `0.41.0 -> 0.42.0` (feature = minor,
   reset patch). Run scoped tests, then full suite before restart.

## Known limitations / follow-ups

- **Settings UI control:** `enable_log_index` is enabled by editing
  `pool_settings.json` (or the API). A Settings UI checkbox is a follow-up (requires
  `POOL_SETTINGS_MAP` entry + `saveSettings()` line + hydrate line in `web_ui/app.js`).
  The `INDEX_DISABLED_MSG` is honest about this.
- **First-search latency:** The initial index build is synchronous and can be slow
  with many large logs. A boot-time build behind the flag or a size cap is a
  possible optimization (spec Open Question).

## Non-goals / decisions

- No logger write-hook; JSONL stays source of truth; index rebuilds incrementally on
  each search (cheap mtime/size stat pass).
- No `tool.py`; the agent tool is the existing `read_logs` search mode.
- No `extra`-field indexing in v1 (revisit spec open question).
- Knowledge index covers `.agent_lessons/*.md` (work folders) and
  `agents/global/skills/*/SKILL.md` only in v1. No indexing of `.bug_tracker/`,
  `admin_suggestion_box/`, or `.agent_lessons/` subdirectory hubs (revisit later).
- Skill repo path resolved via the existing skill registry (`agents/global/skills/`);
  no new config key needed.
- Index DB lives inside the already instance-scoped log dir, so `AGENT_CASCADE_INSTANCE_ID`
  isolation is inherited.
