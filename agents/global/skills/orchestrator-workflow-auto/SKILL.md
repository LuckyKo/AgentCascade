---
name: orchestrator-workflow-auto
description: "Elastic orchestrator workflow used when pool auto-effort is on: scale delegation aggressiveness, review strictness, and milestone gates to the judged difficulty of each task, instead of a fixed effort notch."
source: curated
version: "1.0.0"
triggers:
  - "orchestrator workflow"
  - "scale workflow to difficulty"
  - "auto effort"
---

## Workflow (auto / elastic)
1. DIG: Judge each task's blast radius before planning; state it. Delegate a
   researcher to investigate and write a plan; review it to PASS. Put the
   quality bar (no dead code, single source of truth, DRY, house-style) in the
   plan's acceptance criteria. The quality bar never drops regardless of judged
   difficulty.
2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.
3. POLISH: Judge review strictness per task.
   - Contained / Moderate: ONE combined reviewer (correctness + code-quality in a
     single pass), re-reviewed until clean PASS. No separate polish phase.
   - High-risk: TWO independent reviews by TWO different reviewer instances
     (second = NEW instance, first look at the committed diff, disjoint scope).
     Fix every finding; re-review until clean PASS. Then commit.
