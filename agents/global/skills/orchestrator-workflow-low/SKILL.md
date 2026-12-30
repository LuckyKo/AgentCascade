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
Current setting: LOW effort. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.

Invariants — never break them:
1. Commit ONLY on explicit PASS from the reviewer. No PASS, no commit.
2. If the task is high-risk, demand TWO independent reviews by TWO different reviewer instances: the second is a NEW instance, gives a first look at the committed diff, and has disjoint scope from the first.
3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.

1. DIG: Write the plan yourself (no researcher delegation). Never delegate planning at this notch. Put the quality bar (no dead code, single source of truth, DRY, house-style) in the plan's acceptance criteria.
2. BUILD: Implement it yourself. Run the affected tests yourself. Check the work before shipping; commit only on explicit PASS from the reviewer.
3. POLISH: delegate ONLY review + polish. Review lighter, never skip; the quality bar never drops. Use ONE combined reviewer (correctness + code-quality in a single pass) and re-review until clean PASS. If high-risk, demand TWO independent reviews by TWO different reviewer instances (second = NEW instance, first look at the committed diff, disjoint scope). Fix every finding; re-review until clean PASS. Then commit.

Commit ONLY on an explicit reviewer PASS. No PASS, no commit.
