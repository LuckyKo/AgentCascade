---
name: orchestrator-workflow-medium
description: "Orchestrator workflow at the medium effort notch: delegation-first with a single combined reviewer by default, lighter milestone gating, and the quality bar never dropping."
source: curated
version: "1.0.0"
triggers:
  - "orchestrator workflow"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
1. DIG: Delegate a researcher to investigate and write a plan; review it to PASS. Put the
   quality bar (no dead code, single source of truth, DRY, house-style) in the plan's
   acceptance criteria.
2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.
3. POLISH:
   - Contained / Moderate: ONE combined reviewer (correctness + code-quality in a
     single pass), re-reviewed until clean PASS. No separate polish phase.
   - High-risk: TWO independent reviews by TWO different reviewer instances
     (second = NEW instance, first look at the committed diff, disjoint scope).
     Fix every finding; re-review until clean PASS. Then commit.
