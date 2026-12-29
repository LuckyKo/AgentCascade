---
name: orchestrator-workflow-medium
description: "Orchestrator workflow at the medium effort notch: delegate plan + build to a coder, delegate review + polish in one combined pass, and the quality bar never drops."
source: curated
version: "1.0.0"
triggers:
  - "orchestrator workflow"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
1. DIG: Delegate plan AND build to a coder in one delegation (no separate
   researcher delegation), with explicit instructions to DIG/plan before
   building: investigate, write a plan, review it to PASS internally, and put
   the quality bar (no dead code, single source of truth, DRY, house-style) in
   the plan's acceptance criteria. The quality bar never drops.
2. BUILD: In the same delegation, the coder builds only after the plan passes
   internally, then review; commit only on explicit PASS from the reviewer.
3. POLISH: delegate review + polish in one — ONE combined reviewer
   (correctness + code-quality in a single pass), re-review until clean PASS.
   High-risk: TWO independent reviews by TWO different reviewer instances
   (second = NEW instance, first look at the committed diff, disjoint scope).
   Fix every finding; re-review until clean PASS. Then commit.
