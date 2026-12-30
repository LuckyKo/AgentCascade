---
name: extract-plan-citation-forms-before-resolving
description: Inventory the real citation forms in a plan/report before writing or running a resolver — en-dash ranges, comma-and-range mixes, `:NNN` continuations, prose anchors, fenced-traceback provenance, and the exact-path-before-stem resolution order.
version: 1.0.0
tags: [verification, citations, plan-review, review-hygiene]
scope: [global]
aliases: [citation form inventory, file:line extraction]
related: "[[polish-citation-and-header-hygiene]] [[verify-reviewer-citation-objections-before-applying]] [[adjudicate-claim-attribution-not-just-line-number]]"
confidence: verified
author: researcher_dig_0727_20261226_104522238015.jsonl
triggers:
  - "verify file:line citations in a plan"
  - "citation resolver / anchor checker"
  - "plan-citation bulk resolver"
  - "line anchors vs live tree"
  - "audit citation drift in a report"
---

# Extract every citation form before you resolve any of them

A resolver written against `file.py:NNN` silently under-counts. Measured on three real plans
(BUG_0725_plan.md 37 tokens, BUG_0726_plan.md 38, REGRESSION_CLEANUP_20261225_plan.md 113):
only **48 of 113** carried a `:NNN`; **65 were bare or path-only tokens**. Sample the corpus and
classify first, then write the extractor.

## The 10 forms, with the trap each one hides

| Form | Live example | Trap |
|---|---|---|
| pkg-relative + line | `agent_cascade/settings_registry.py:620` | needs root-relative match, not just stem |
| bare basename + line | `log.py:361` | ambiguous stems exist; rank, never silently pick |
| ASCII-dash range | `_scratch/gguf_head.py:28-31` | — |
| **en-dash range (U+2013)** | `settings_registry.py:308–312` | ASCII-only regex drops these **silently** |
| comma list | `gguf_head.py:70,87` | only first number read |
| mixed range + list | `tests/gguf_bytes.py:7-13,72` | needs per-segment splitting |
| **filename once, `:NNN` continuations** | `test_compaction_reviewer_gate.py:500 / :503 / :509`, backticked `` `:356–359` `` | must carry last-seen filename across the line |
| absolute cross-repo path | `N:\...\llama-autoloader\server.py` | resolves outside the default root — a MISS here is a wrong-root miss |
| prose anchors | `(lines 139–223)`, `around **L488–490**` | never colon-form; restrict to backticked spans or you capture every prose number |
| transcribed | `` `settings.py:2059` per the BUG_0710 workspace-tracker `` | second-hand number, highest miss prior |

## Resolution order (build the index lazily, never persist it)

Walked 1235 `.py/.cpp/.hpp` in AgentCascade in **5.5 s** — an on-the-fly index is cheap and correct,
so there is no need for a cached one. Order matters:

1. **Exact path** (root + relative, then absolute verbatim). Path-prefixed cites (`scripts/x.py`,
   `tests/compression/y.py`) return **0 hits** in a basename-only index — this must come first.
2. **Unique stem** → resolve.
3. **Ambiguous stem** → rank (doc's own dir, then `agent_cascade/` over `tests/` unless the clause
   names a test, then shortest path), print ALL candidates, flag the pick low-confidence.
4. **Symbol grep fallback** — take the quoted symbol/snippet from the citation's line, grep roots,
   report cited number vs grepped number (that delta is the drift you want).
5. Unresolved → MISS, but **print the roots searched** so a sibling-repo miss reads as wrong-root.

## Hit/miss is not enough — two orthogonal checks

- **Behavioural clause**: same line (or enclosing cell) contains a clause verb
  (`calls|invokes|raises|rejects|guards|sets|writes|returns|emits|forwards|skips|blocks|drops|holds|
  releases|resets|transitions|bypasses|defers|falls back|pins`) or an absolute
  (`only|never|always|unconditionally|is not the cause`). For those, ALSO print the symbol's
  caller/handler sites — the cited line can resolve verbatim while the clause is false.
- **Provenance guard**: a citation inside a fenced block whose opener/body matches
  `Traceback (most recent call last)`, `File "...", line N`, `console.log`, a
  `- NNN - LEVEL -` log record header, `PASSED/FAILED`, or is qualified by
  `per the … tracker` / `from the log` / `in the traceback` is **log-provenance**: the number is a
  write-time source line embedded in a log. Do NOT trust it — re-grep the quoted symbol and report
  the true line(s) plus the file's current line count. Do NOT blindly reject it either: a traceback
  line can coincide with a real source line (test files are the worst case). Print the context
  window and let the human adjudicate.

## Tips

- Normalize dash chars (`-–—~`) once, then split segments; never assume one range.
- Count bucket sums == tokens extracted, always. A dropped token looks like a clean report.
- Prose `line N` without a path is ambiguous by construction — require a backticked span that also
  holds a path or symbol name before honouring it.
- Print `git rev-parse --short HEAD` per root as an advisory line: results are tree-state-dependent.
- Related: [[polish-citation-and-header-hygiene]] fixes drifted cites; [[adjudicate-claim-attribution-not-just-line-number]] catches wrong-owner attributions; this skill is the extraction/ordering layer both of them assume.
