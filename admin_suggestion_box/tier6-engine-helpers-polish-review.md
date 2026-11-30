# Tier 6 POLISH Review — engine/helpers.py

| Issue | Severity | Location | Fix |
|-------|----------|----------|-----|
| `_build_session_metadata` duplicates the System line, the operation_manager workspace read, and the Working Dir / Extra Paths emission **verbatim** across both the `if not stable:` and `else:` branches | 🟠 Major | 1012-1015 / 1065-1068 (ts+System); 1027-1033 / 1073-1078 (om read); 1054-1058 / 1083-1087 (emit) | Hoist ts/System, the om-based working_dir/extra_ro/extra_rw read, and the Working Dir/Extra Paths emit ABOVE the branch. Let the branch only add the volatile Supervisor block + `log_path` line + the logger-metadata fallback for non-stable classes. The M1 comment's intent (one guard for volatile lines) does not require duplicating the *non*-volatile ones. |
| `_inject_skills_to_system_message` hand-rolls an AVAILABLE AGENTS section-boundary regex that the generic `_replace_section`/`_replace_resources_block` helper already provides | 🟡 Minor | 795-807 vs 1094-1129 | Reuse `_replace_section` for the insert point instead of the ad-hoc `## AVAILABLE AGENTS\s*(.*?)(?=\n\n##\|\Z)` pattern + append fallback. |
| `_build_resources_block` guards `hasattr(template,'function_map')` then calls `template.function_map.keys()`, but `_get_active_functions_from_template` returns `[]` when function_map is None — the two disagree on whether None is reachable | 🟡 Minor | 631, 642 | None-guard the `.keys()` deref to match `_get_active_functions_from_template` (L258-259). |
| `_normalize_thinking_blocks` runs two back-to-back `isinstance(text, str)` guards | 🟡 Minor | 433, 435 | Collapse to one `if not isinstance(text,str): return text`, then the length guard. |
| Dangling `# (Issue` comment fragments — truncated dead text from de-changelog cleanup | 🟡 Minor | 432, 507 | Delete the fragments (or restore lost bug refs); they read as orphaned text. |
| `_make_usage_callback` re-imports `logger` inside the except block; it is already imported at module top | 🔵 Nit | 346 (cf. 19) | Drop the redundant inner import. |

## Context

`engine/helpers.py` (1146 lines, ~55 KB) is the Phase-1 verbatim extraction of module-level
pure/near-pure helpers and a small `SleepAction` enum from `execution_engine.py`
(names/bodies unchanged). Responsibilities: skill re-derive/merge, MCP tool-offer ordering,
LLM callback factories, thinking-block/tool-call normalization, incomplete-state detection,
and system-prompt block builders (resources, skills, session metadata) + section-replacement
utilities. Largest function is `_build_session_metadata` (~133 lines) — the stable/non-stable
split drove the bulk of the duplication above. `order_offered_tool_names` (~70 lines) is
second-largest but its logic is clean (comment-heavy, not complexity-heavy).

Verdict: NEEDS WORK (findings only — no changes authored).
