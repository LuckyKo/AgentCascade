# POLISH Review: telemetry.py

Date: 2026-11-30
File: agent_cascade/telemetry.py (135.9 KB, 2644 lines)
Status: Read-only review, no changes made

## Findings

### 1. [Major] — Changelog archaeology pollutes comments (AGENTS.md violation)
**Line:** L73, L255, L295, L1366, L1437, L1499, L1532, L1616, L2257, L2470, L2481 (21 total sites)
**Issue:** Inline comments carry development-plan debris: `# (borrow-audit #7)` (×8), `# (Slice 2)`, `Slice 4 may re-baseline`, `Per-DNA-version aggregates (Phase 1)`, `# BUG 8 fix`, `# Update per-config latency fields (BUG 5 fix)`, `# todo.md:105 —`, and scratch-model narrative `dflash2 / Swift-1.5` (L1534-1536). These reference tickets/scratchpads that do not exist for future readers and rot.
**Fix:** Strip every ticket/Phase/Slice/todo.md/bug-ID marker and the model-name anecdotes, keeping only the behavior each comment explains (purpose, invariant, unit).

### 2. [Major] — God-method: `record_llm_call_end` (L1318–1555, 238 lines, one lock block)
**Line:** L1318
**Issue:** A single method does: three-tier output-token fallback (L1325-1360), cache-waste diagnosis (L1366-1406), session-spend cost accounting (L1408-1435), KV-miss debug logging (L1437-1455), event assembly (L1460-1471), session stats (L1482-1497), per-instance accumulators (L1499-1510), and turn/config/agent-class attribution (L1513-1553). Unreviewable and high lock-hold time.
**Fix:** Extract `_estimate_output_tokens(call, est, last_output)` and `_credit_call_stats(call, turn, actual_output, latency_ms, streaming_time_ms)`; keep only token resolution + event emit in the lock.

### 3. [Minor] — Redundant nested cost guard (dead branch)
**Line:** L1425 and L1434
**Issue:** `if _call_cost:` (L1425) already gates the block; `_call_cost` is never reassigned before L1434, so the inner `if _call_cost:` is always True — the unpriced `else` path is unreachable.
**Fix:** Delete the inner `if _call_cost:` at L1434 and apply `_iu['cost'] += _call_cost` directly inside the outer guard.

### 4. [Minor] — Duplicated fingerprint-credit + token re-extraction logic
**Line:** L1379 vs L1443-1444; L1395 vs L1539
**Issue:** `int(call.get('classified_prompt_tokens') or call.get('input_tokens_est') or 0)` (L1379) and `int(call.get('classified_prompt_tokens') or 0)` (L1443) re-extract the same field in two blocks with subtly different fallbacks — a divergence risk. The "resolved-or-configured fingerprint" credit target is also independently derived in the waste block (L1395) and the turn block (L1539-1540), which can silently disagree.
**Fix:** Compute `prompt_tokens` and `credit_fp` once at the top of the method and reuse the single resolved value in both attribution sites.

### 5. [Minor] — No-op wrappers + paragraph-length internal-narrative comments in `_write_to_file`
**Line:** L2508-2513, L2538-2547, L2568-2572; L2578-2585 / L2587-2594
**Issue:** `_write_critical_event` and `_write_event` are one-line pass-throughs to `_write_to_file(…, raise_on_error=bool)` (near-zero value, two indirections). `_write_to_file` carries three multi-line design-diary comments (e.g. "recursion guard half #1 … exclusion above is half #2", "never held across the serialize+file-write … re-acquires the RLock") that explain implementation mechanics rather than what the code does.
**Fix:** Collapse the wrapper comments to a single line each stating the contract (atomicity, checkpoint cadence, raise vs swallow); consider dropping the two wrapper methods in favor of explicit `_write_to_file(event, raise_on_error=…)` call sites.

Verdict: NEEDS WORK — core logic is sound, but Finding 1 (comment hygiene) and Finding 2 (god-method) must be addressed; 3-5 are cleanup.
