# POLISH Review: pool/core.py (AgentPool)

Date: 2026-11-29
File: agent_cascade/pool/core.py (61.2 KB, 1086 lines)
Status: Read-only review, no changes made

## Findings

### 1. Major — False "legacy / kept for compat" comment on actively-used state
**Line:** L212
**Issue:** `self._halted_instances: set = set()  # per-instance halt state (legacy, kept for compat)` is actively used in 10+ files (slots.py add/discard/is-halted, session_io.py save/restore, snapshot.py serialize/restore, ws_handlers.py clear, child_runner.py/run_agent_unified.py halt detection). The comment invites a future agent to delete a live field.
**Fix:** Rewrite to state what it IS: "per-instance manual-halt state; paired with `_compression_halted` (manual halt = in this set but not that one)."

### 2. Major — Changelog archaeology / research pointer in scoring block
**Line:** L375–377
**Issue:** `# Phase C scoring constants (research §5/§7): ... before Phase E lands the named settings; once E adds the keys, saved values flow through unchanged.` — "Phase C/E" plan refs and "research §5/§7" are forbidden by AGENTS.md (no phase/version archaeology).
**Fix:** State the behavior only: "These keys are optional in llm_cfg; defaults match manager.py and every value is re-clamped via settings.SKILL_SCORE_SETTINGS."

### 3. Major — `__init__` is a 355-line God-method
**Line:** L102–456
**Issue:** `__init__` (L102) through `has_active_agent` (L457) does all registry setup, several `boot_timing.Phase(...)` blocks, skill rebalance, candidate-eval + idle-tick thread spawn, memory-hint init, and discovery inline — ~355 lines, multiple concerns, hard to test in isolation.
**Fix:** Extract cohesive setup into private helpers (e.g. `_init_background_timers()`, `_init_memory_hint()`) called from `__init__`; keep registry/state init in the constructor.

### 4. Major — Duplicated teardown: `stopped.setter` re-implements `shutdown()`
**Line:** L508–537
**Issue:** `stopped.setter` performs try/except stop+idle/candidate-eval/skill-cache/memory-hint/async-registry teardown that overlaps `shutdown()` (L576–692) — two divergent code paths for the same teardown, a drift hazard (memory-hint stop already differs).
**Fix:** Have the setter delegate to the shared teardown path (or a small `_stop_background_services()`) so there is one source of truth.

### 5. Minor — Scattered plan/provenance pointers in section headers
**Line:** L434, L606
**Issue:** L434 `# ── Memory-Hint System (feature: memory_hint, plan §2.2 / §6.3) ──` and L606 `# ── (1) idle-checker: bounded stop+join (the previously-dead stop_and_join) ──` carry plan-section refs and "previously-dead" history that mean nothing to future readers.
**Fix:** Drop `plan §2.2 / §6.3` and `(the previously-dead stop_and_join)`; keep only the what-it-does clause.

Verdict: NEEDS WORK (no correctness bugs observed; issues are stale/false comments, a God-method, duplicated teardown, and convention-violating plan/research refs).
