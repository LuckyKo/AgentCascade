# Tier 6 POLISH Review — compression/handler.py

| Issue | Severity | Location | Fix |
|-------|----------|----------|-----|
| Cross-file cooldown gate is duplicated AND self-defeating. `engine/compression_exec.py:187-199` re-implements the cooldown math, and on the critical "override" path sets `_last_force_compress_time = now` (L198) then calls `_force_compression` (L202) → `handler.check_cooldown` (L222), which reads that fresh timestamp, sees `elapsed ≈ 0 < cooldown`, and returns True (skip, L861-872). The "Overriding cooldown… must compress" log (exec L194-197) is immediately contradicted by "cooldown active — skipping" (handler L862): the override never compresses, and the fresh stamp re-arms cooldown every turn until the max-attempts raise. | 🟠 Major | compression/handler.py:841-878 vs engine/compression_exec.py:187-202 | `check_cooldown` is the sole owner (it already holds the lock, timestamp, counter, warning injection, and receives `usage_pct`). Drop the exec lock block and route the critical-override intent *through* `check_cooldown` (e.g. pass a `force_bypass_cooldown` flag) instead of pre-bumping the stamp and letting the gate veto it. |
| Byte-identical "measure working set + inject compression warning" block appears twice: `check_cooldown` L866-871 and `execute_force_compression` L950-955 (`_count_history_tokens` + `_get_active_functions_for_counting` + `_inject_compression_warning` + `_get_effective_limit`). The failure-backoff skip (L945-956) is a third site needing the same line. | 🟡 Minor | 866-871 vs 950-955 (and 945-956) | Extract a private `_inject_usage_warning(instance, usage_pct)` helper; all three call sites collapse to one line. |
| Post-compression finalize sequence (`_authoritative_usage` → `_format_compression_feedback` → append notification → set suppress-loop flag) is repeated across three compression entrypoints: `execute_force_compression` (L1017-1032), `handle_compress_tool` (L1268), `handle_compress_command` (L1452). Marker-scan loops and double `get_conversation` re-fetches (L997 + L1023) add churn. | 🟡 Minor | 1017-1032 vs 1268 vs 1452 | Extract a `_finalize_compression(instance, result, conv, label)` helper covering readout + feedback + append + loop-suppress, reused by all three paths. |
| `_assemble_tool_result` (573-756, ~184 lines) duplicates drain + truncation-notice logic between the multimodal and text paths: cache/warning/pending drains at L652-654 mirror L736-742; truncation notice at L658-661 mirrors L748-754; `was_truncated`/`clear_truncation_state()` run twice (L643-644 vs L701-704). | 🔵 Nit | 573-756 (652-654 vs 736-742, 658-661 vs 748-754) | Acceptable given multimodal branching, but the method is at the readability ceiling — consider extracting the common text-path drain chain into a small private helper to shave ~15 lines. |

## Context

`agent_cascade/compression/handler.py` (1600 lines, 80.7 KB) is the `CompressionHandler`
class — the compression coordination layer: usage/cooldown/overfeeding gates
(`check_cooldown`/`check_overfeeding`), forced-compression execution and working-set
rebuild (`execute_force_compression`), tool-result assembly with notification/warning
truncation layout (`_assemble_tool_result`), the compress/rollback tool + command
handlers, and the drain helpers that fold cache notices and pending compression
notifications into the next tool result or user message. Largest/most complex
functions: `_assemble_tool_result` (~184 lines), `execute_force_compression` (~154
lines), `handle_compress_command` (~131 lines). The headline finding (1) is the
cooldown-gate duplication called out in the cross-file item: handler's
`check_cooldown` should be the single owner; the engine's parallel gate is redundant
and, on the critical path, actively defeats the compression it was meant to force.

Note: the task referenced `engine/handler.py`; the actual target is
`agent_cascade/compression/handler.py`. `check_cooldown` is at L841-878 (not L859-876
as cited in the prior compression_exec review).
