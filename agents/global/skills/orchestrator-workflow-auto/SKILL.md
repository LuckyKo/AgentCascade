---
name: orchestrator-workflow-auto
description: "Elastic orchestrator workflow used when pool auto-effort is on: scale delegation aggressiveness, review strictness, and milestone gates to the judged difficulty of each task, instead of a fixed effort notch."
source: curated
version: "1.0.1"
triggers:
  - "orchestrator workflow"
  - "scale workflow to difficulty"
  - "auto effort"
---

## Workflow (auto / elastic)
Current setting: AUTO effort. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.

Invariants — never break them:
1. Commit ONLY on explicit PASS from the reviewer (or your own explicit self-review PASS in the solo low fallback below). No PASS, no commit.
2. If the task is high-risk, demand TWO independent reviews by TWO different reviewer instances: the second is a NEW instance, gives a first look at the committed diff, and has disjoint scope from the first.
3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.

1. DIG: Judge each task's blast radius before planning; state it. Delegate a researcher to investigate and write a plan; review it to PASS. Put the quality bar (no dead code, single source of truth, DRY, house-style) in the plan's acceptance criteria. The quality bar never drops regardless of judged difficulty.
2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.
3. POLISH: Judge review strictness per task.
   - Contained / Moderate: Use ONE combined reviewer (correctness + code-quality in a single pass); re-review until clean PASS. No separate polish phase.
   - High-risk: Demand TWO independent reviews by TWO different reviewer instances (second = NEW instance, first look at the committed diff, disjoint scope). Fix every finding; re-review until clean PASS. Then commit.

Solo low fallback: if the effective notch is low, or `call_agent` is rejected because low effort allows zero sub-agents (nesting depth 0), do not delegate — run the solo low workflow: self plan, self build, self review + polish, and commit only on your own explicit self-review PASS (high-risk: two separate disjoint-focus self-review passes); say so in your report.

Commit ONLY on an explicit reviewer PASS (or explicit self-review PASS in the solo low fallback). No PASS, no commit.
