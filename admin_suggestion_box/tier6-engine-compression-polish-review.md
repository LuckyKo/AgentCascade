# Tier 6 POLISH Review — engine/compression_exec.py

| Issue | Severity | Location | Fix |
|-------|----------|----------|-----|
| `_check_and_trigger_compression` re-implements the cooldown/counter gate that `compression_handler.check_cooldown` already owns. The L179-191 lock block recomputes `elapsed` vs `compression_force_cooldown` and bumps `_last_force_compress_time`/`_force_compress_count`, then calls `_force_compression` (L194) → `check_cooldown` (`handler.py` L859-876), which is the *authoritative* enforcement that does the same timestamp/counter bump. Two parallel implementations of the same gate on one call path. | 🟠 Major | 179-191 vs compression/handler.py:859-876 | Pick one owner. The engine block never writes `_last_force_compress_time`/`_force_compress_count` on the normal (cooldown-elapsed) path, so its `elapsed`/cooldown math exists only to emit the "override" warning. Fold that warning into `check_cooldown` and drop the duplicated timestamp/counter logic from the engine. |
| Dead sub-condition in the cooldown check: L184 `if elapsed < cooldown and usage_pct > force_threshold:` — the `usage_pct > force_threshold` clause is always True, because the whole block is nested inside `if usage_pct > force_threshold:` at L165. | 🟠 Major | 165 vs 184 | Simplify to `if elapsed < cooldown:`. The redundant re-test is dead and misleads readers into thinking the inner branch guards a different condition. |
| `_check_and_trigger_compression` and `_proactive_compression_check` duplicate the entire "measure usage against effective limit" preamble: the reserve-token read, the `effective_limit = max - reserve` + `if effective_limit <= 0: = max` clamp (159-161 vs 254-256), the `_get_active_functions_for_counting` + lock-protected `_count_history_tokens(llm_messages, instance, functions=active_functions)` block (114,154-155 vs 258-262), and the `usage_pct` formula (163 vs 264). | 🟠 Major | 93,114,154-163 vs 249,258-264 | Extract a shared `_measure_usage(instance, llm_messages) -> (current_tokens, effective_limit, usage_pct)` helper and call it from both. Removes ~15 duplicated lines and guarantees the two thresholds measure the same thing. |
| `_rebuild_working_set` opens four separate `if inst:` guards (L389, L394, L398) that all become no-ops together when `inst` is falsy. Additionally L381's `isinstance(spine_toc, str)` is always True — `spine_toc` is initialized to `''` at L380 and `_render` returns a string. | 🟡 Minor | 381,389,394,398 | Collapse the three trailing `if inst:` blocks into one. Replace L381's `isinstance(spine_toc, str) and spine_toc` with just `if spine_toc:`. |
| `_rebuild_working_set` re-imports `rebuild_working_set` from `agent_cascade.compression.helpers` inside the function (L366) even though that exact module is already imported at module top (L21 imports `compute_discard_count`). | 🟡 Minor | 366 vs 21 | Merge `rebuild_working_set` into the existing top-level `from agent_cascade.compression.helpers import ...` line. (The separate `path_security` import at L300 is fine if it's cycle-avoidance — confirm before hoisting that one.) |

## Context

`engine/compression_exec.py` (507 lines, ~25.6 KB) is the Phase-1 module-split extraction of the
engine-side **fallback-compression** methods (`CompressionExecMixin`) from `execution_engine.py`,
composed into `ExecutionEngine` in `engine/core.py`. Responsibilities: usage measurement +
force-compression triggering (`_check_and_trigger_compression`), proactive post-tool/async-drain
checks (`_proactive_compression_check`), warning injection, inline rollback
(`_inline_rollback_and_hint` / `_rebuild_working_set`), and compressor-window slice selection
(`_find_compression_slice`). Largest function is `_check_and_trigger_compression` (~153 lines) —
its measurement preamble and cooldown gate drive findings 1-3. `_find_compression_slice` (~99 lines)
is second-largest and is the cleanest: its cumulative-token array + fraction-halving loop is
well-structured, and the `range(10)` inner halving budget is correctly distinct from the
caller-owned `FALLBACK_COMPRESSION_MAX_ROUNDS` outer loop in `llm_call.py` (verified, not dead).
`_force_compression` and `_inject_compression_warning` are thin delegation wrappers with no findings.

Note: the requested filename `engine/compression.py` does not exist in the repo; the real
counterpart is `engine/compression_exec.py`.

Verdict: NEEDS WORK (findings only — no changes authored).
