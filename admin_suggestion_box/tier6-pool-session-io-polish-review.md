# POLISH Review: pool/session_io.py

Date: 2026-11-29
File: agent_cascade/pool/session_io.py (56.4 KB, 1064 lines)
Status: Read-only review, no changes made

## Findings

### 1. [Major] — Changelog archaeology violates AGENTS.md conventions
**Lines:** L2, L268, L271, L407, L618, L642, L747, L773, L795, L801, L987
**Issue:** Pervasive bug-ID and plan-file citations embedded in live comments/docstrings: `Moved verbatim from agent_pool.py (Phase 2)` (L2), `(BUG_0045 fix — prevents stale context...)` (L268/L271, L407), `BUG_0207:` (L618), `post-BUG_0362` (L642), `Tier 1.5 fix (BUG_0052 sibling):` (L747), `FIX (todo.md:155):` (L773) and `which would skip the todo.md:155 restart self-heal` (L801), `BUG_0372:` (L795), `(BUG_0441)` (L987). AGENTS.md explicitly bans "no BUG_XXXX, 'Phase X.Y', version refs" and plan/research pointers. These rot as the tracker/todos move on.
**Fix:** Strip every BUG_####/Phase X.Y/todo.md:NNN tag and rewrite each comment to state only the *why* (invariant it protects) without the historical citation.

### 2. [Major] — `load_session_from_log` is a 292-line monolith (L590–881)
**Lines:** L590–881
**Issue:** A single method spanning parse, name/identity resolution (incl. an ENABLE_STACK_SWAP branch, L634–654), instance dismissal, message construction, AgentInstance creation with 6 inline side-effects (kv_birth_ts L740–746, `_pool_ref` L753, deferred KV L756, MCP re-derive L761–768, metadata injection L782–793, prompt-freeze L802) all inside `with self._execution._state_lock:` — the lock body itself is ~85 lines (L717–802), logger setup, skills injection, and notification. Eleven separate `try/except` blocks swallow errors independently, making failure semantics opaque and the function untestable in isolation.
**Fix:** Extract the in-lock post-creation setup (L734–802) into `_hydrate_restored_instance(new_inst, cleaned, metadata)` and the logger block (L804–851) into `_attach_logger_for_load(...)`; keep the public method as an orchestrator.

### 3. [Minor] — Duplicated workspace path-resolution logic
**Lines:** L491–494 and L623–626
**Issue:** Identical relative-path resolution duplicated verbatim — `ws = self._logger.workspace_dir if self._logger.workspace_dir else Path(DEFAULT_WORKSPACE); potential_path = ws / potential_path` — the comment at L622 even admits "Reuse the same relative-path resolution as _parse_json_input". Two copies will drift.
**Fix:** Add `_resolve_log_path(log_input) -> Path` helper and call it from both sites.

### 4. [Minor] — Duplicated BOOL_LEAK dict-filter block
**Lines:** L529–531, L538 and L583–585
**Issue:** The same `[msg for msg in X if isinstance(msg, dict)]` + `if len(filtered) != len(...): logger.debug("filtered N non-dict items")` guard is written three times across `_parse_json_input` and `_parse_json_line`.
**Fix:** Factor a `_filter_dicts(items, source_tag)` helper returning the filtered list with the debug log.

### 5. [Minor] — Redundant docstring repetition and double `hasattr` guard in `stop_session`
**Lines:** L268 vs L271; L299 vs L425
**Issue:** L268 ("6. Dismiss sub-agent instances (BUG_0045 fix...)") and L271 ("Does: - Dismiss sub-agent instances (BUG_0045 fix...)") state the identical fact twice within one docstring. Additionally `if hasattr(self, 'api_router') and self.api_router:` is repeated at L299 and L425 — an always-true over-guard that also silently degrades the step if the attribute were missing.
**Fix:** Delete the duplicated L270–271 "Does:" bullet (Step 6 in the ordered list already covers it) and assert/reference `self.api_router` once.

Verdict: NEEDS WORK — items 1-2 are mandatory (convention violation + God-method); 3-5 are safe simplifications.
