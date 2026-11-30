# POLISH Review: engine/core.py (ExecutionEngine)

Date: 2026-11-29
File: agent_cascade/engine/core.py (21.6 KB, 438 lines)
Status: Read-only review, no changes made

## Findings

### 1. [Major] — Pervasive changelog archaeology / provenance comments
**Line:** L1, L39-45, L84, L105, L113-119, L153
**Issue:** AGENTS.md bans `BUG_XXXX`, "Phase X.Y", and provenance. File violates it throughout: `BUG_0359:` (L105); `Phase 4.1`/`4.2`/`4.3`/`4.4` init comments (L113-119); `Phase 1 module-split` + "moved VERBATIM" (L1, L18); dead-constant-locus notes (L39-45: "REACQUIRE_TIMEOUT relocated to settings.py (plan §3.4.1)", "MAX_TEXT_LENGTH_FOR_REGEX now lives in helpers.py", "SAMPLING_AND_LIMIT_KEYS lives in llm_call.py"); `plans/engine_core_audit_2026-10-23.md` pointer (L84); `research §15` (L153).
**Fix:** Strip every provenance/version/bug-ID note; keep only what explains current behavior.

### 2. [Major] — Truncated comment contradicts code (broken `_mark_activity` loop)
**Line:** L357-364
**Issue:** Comment fragment `# Mark activity OUTSIDE the lock to reduce hold time (Fix` ends mid-sentence, then `# Call once per message, not in a nested loop` — but the code does `for _ in processed_messages: self.pool._mark_activity(inst_name)`, i.e. N calls, the opposite of "once". Dead intent or wrong logic.
**Fix:** Drop the loop and call `_mark_activity(inst_name)` once (or per-message only if semantics truly require it); delete the broken comment.

### 3. [Minor] — Unreachable `else` branch in `_drain_and_inject`
**Line:** L309-310
**Issue:** L301-302 sets `drain_fn = self.pool.drain_queue` whenever `drain_fn is None and items is None`, so by L305 the `else: return False` at L309 can never be reached. Dead code.
**Fix:** Remove the `else` clause; the L307 `elif` is already the terminal fallthrough.

### 4. [Minor] — Dead defensive `hasattr(self, 'pool')` guard
**Line:** L156
**Issue:** `sm = getattr(self.pool, 'skill_manager', None) if hasattr(self, 'pool') else None` — `self.pool` is assigned unconditionally in `__init__` (L104) and used directly elsewhere (L140, L219). The `hasattr` branch is an unreachable guard (over-engineering).
**Fix:** Simplify to `sm = getattr(self.pool, 'skill_manager', None)`.

### 5. [Minor] — Redundant post-early-return guards + inconsistent empty return
**Line:** L327-328, L332, L367
**Issue:** L327-328 returns `True` when `raw_data` was non-empty but every item filtered out (zero messages injected) — contradicts docstring "Returns True if any messages were injected". After that early return, `processed_messages` is guaranteed non-empty, making `if self.compression_handler and processed_messages` (L332) and `if processed_messages` (L367) redundant checks.
**Fix:** Return `False` at L328 (nothing injected) or rename semantics; drop the two redundant `processed_messages` truthiness guards.

Verdict: NEEDS WORK — findings 1 and 2 are mandatory cleanup; 3-5 are safe simplifications.
