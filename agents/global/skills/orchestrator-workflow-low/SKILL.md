---
name: orchestrator-workflow-low
description: "Orchestrator workflow at the low effort notch: concise, do contained work yourself, review lighter — but check the work before shipping and the quality bar never drops."
source: curated
version: "1.0.0"
triggers:
  - "orchestrator workflow"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
1. DIG: Moderate+ only: delegate a researcher for a plan; review to PASS, quality
   bar in acceptance criteria. Contained: no separate plan.
2. BUILD: Do contained work yourself; delegate the rest. Run the affected tests
   yourself for work you do yourself. Check the work before shipping; commit only
   on explicit PASS from the reviewer.
3. POLISH: Review lighter, never skip. Contained / Moderate: ONE combined
   reviewer, re-review until PASS. High-risk: TWO independent reviews by TWO
   different reviewer instances (second = NEW instance, first look at the
   committed diff, disjoint scope). Fix findings; re-review until clean PASS.
   Then commit.
