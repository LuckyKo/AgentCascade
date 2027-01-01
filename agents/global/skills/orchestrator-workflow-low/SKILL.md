---
name: orchestrator-workflow-low
description: "Orchestrator workflow at the low effort notch: solo self plan + self build + self review/polish — zero sub-agents (delegation is rejected); the quality bar never drops."
source: curated
version: "1.1.0"
triggers:
  - "orchestrator workflow low"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
Current setting: LOW effort. At this notch you may spawn ZERO sub-agents (`call_agent` is rejected by the nesting-depth gate), so do every step yourself. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.

Invariants — never break them:
1. Commit ONLY after your own explicit self-review PASS. No PASS, no commit.
2. If the task is high-risk, do TWO separate self-review passes with disjoint focus (correctness, then quality/house-style over the full diff to be committed) before committing. State in your report that low effort allows zero sub-agents, so review was self-review.
3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.

Follow these steps:
1. DIG: Write the plan yourself (no researcher delegation). Put the quality bar (no dead code, single source of truth, DRY, house-style) in the plan's acceptance criteria.
2. BUILD: Implement it yourself. Run the affected tests yourself. Check the work before shipping.
3. REVIEW + POLISH: Do a dedicated self-review pass over your diff (correctness + code-quality). Review lighter, never skip; the quality bar never drops. Fix every finding and re-review until clean PASS. If high-risk, do the two disjoint-focus self-review passes from Invariant 2. Then commit.

Commit ONLY on an explicit self-review PASS. No PASS, no commit.
