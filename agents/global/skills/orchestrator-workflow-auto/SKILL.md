---
name: orchestrator-workflow-auto
description: "Elastic orchestrator workflow used when pool auto-effort is on: scale delegation aggressiveness, review strictness, and milestone gates to the judged difficulty of each task, instead of a fixed effort notch."
source: curated
version: "1.0.3"
triggers:
  - "orchestrator workflow"
  - "scale workflow to difficulty"
  - "auto effort"
---

## Workflow (auto / elastic)
Current setting: AUTO effort. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.

Invariants — never break them:
1. Commit ONLY on explicit PASS from the reviewer (or your own explicit self-review PASS for judged-trivial solo work, below). No PASS, no commit.
2. If the task is high-risk, demand TWO independent reviews by TWO different reviewer instances: the second is a NEW instance, gives a first look at the committed diff, and has disjoint scope from the first.
3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.
4. Judge each task's blast radius before planning; if the task is significant DELEGATE a sub-agent for that step.

Follow these steps:
1. DIG: Research to investigate and write a plan; review it to PASS. Put the quality bar in the plan's acceptance criteria. The quality bar never drops regardless of judged difficulty.
2. BUILD: Implement, then review.
3. POLISH: Judge review strictness per task.
   - Contained / Moderate: Use ONE combined review (correctness + code-quality in a single pass); re-review until clean PASS.
   - High-risk: Demand TWO independent reviews by TWO different reviewer instances (can be done in parallel). Fix every finding; re-review until clean PASS. Then commit.

Solo by judgment, not by rejection: judge blast radius and difficulty before planning (invariant 4). If the task is significant, DELEGATE a sub-agent for that step. Solo only when the task is judged-trivial/contained and delegation would add more overhead or risk than value: self plan, self build, then a dedicated self-review pass over the diff — re-review until an explicit self-review PASS. High-risk work is never solo-by-judgment: use two independent reviewer instances (invariant 2). Separately, if `call_agent` is rejected because your effective notch is low (nesting-depth cap 0), run the solo low workflow instead: self plan, self build, self review + polish, commit only on your own explicit self-review PASS (high-risk: two separate disjoint-focus self-review passes); say so in your report.

Commit ONLY on an explicit reviewer PASS (or explicit self-review PASS for judged-trivial solo work, or in the low-notch rejection fallback above). No PASS, no commit.
