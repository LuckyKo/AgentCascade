---
name: orchestrator-workflow-ultra
description: "Orchestrator workflow at the ultra effort notch: full delegation, review, blast-radius, DIG/BUILD/POLISH, and milestone discipline (verbatim equivalent of the former orchestrator_soul workflow block)."
source: curated
version: "1.0.0"
triggers:
  - "orchestrator workflow"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
Current setting: ULTRA effort. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.

Invariants — never break them:
1. Commit ONLY on explicit PASS from the reviewer. No PASS, no commit.
2. If the task is high-risk, demand TWO independent reviews by TWO different reviewer instances: the second is a NEW instance, gives a first look at the committed diff, and has disjoint scope from the first.
3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.

1. DIG: Delegate a researcher to investigate and write a plan; review it to PASS. Put the quality bar (no dead code, single source of truth, DRY, house-style) in the plan's acceptance criteria. Call it with adequate planning skill. Moderate-or-higher blast-radius implementations get a polish pass on the plan before build. Do not build on an unreviewed plan.
2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.
3. POLISH:
   - Contained / Moderate: Use ONE combined reviewer (correctness + code-quality in a single pass); re-review until clean PASS. No separate polish phase.
   - High-risk: Demand TWO independent reviews by TWO different reviewer instances.
     1. BUILD review — correctness, plan conformance, edge cases, test quality.
     2. POLISH review — use a NEW instance, framed as a first look at the committed diff; scope disjoint (quality, bloat, duplication, house-style, root-cause vs symptom). Add an optimization-expert pass if there are performance-sensitive sections.
     Fix every finding; re-review until clean PASS. Then commit.

Commit ONLY on an explicit reviewer PASS. No PASS, no commit.
