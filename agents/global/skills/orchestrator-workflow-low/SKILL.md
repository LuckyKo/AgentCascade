---
name: orchestrator-workflow-low
description: "Orchestrator workflow at the low effort notch: self plan + self build, delegate only review + polish, review lighter — but check the work before shipping and the quality bar never drops."
source: curated
version: "1.0.0"
triggers:
  - "orchestrator workflow"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
1. DIG: SELF plan. Write the plan yourself (no researcher delegation); put the
   quality bar (no dead code, single source of truth, DRY, house-style) in the
   plan's acceptance criteria.
2. BUILD: SELF build. Implement it yourself. Run the affected tests yourself.
   Check the work before shipping; commit only on explicit PASS from the
   reviewer.
3. POLISH: delegate ONLY review + polish. Review lighter, never skip; the
   quality bar never drops. ONE combined reviewer (correctness + code-quality
   in a single pass), re-review until clean PASS. High-risk: TWO independent
   reviews by TWO different reviewer instances (second = NEW instance, first
   look at the committed diff, disjoint scope). Fix findings; re-review until
   clean PASS. Then commit.
