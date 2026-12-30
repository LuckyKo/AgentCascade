---
name: orchestrator-workflow-medium
description: "Orchestrator workflow at the medium effort notch: delegate plan + build to a coder, delegate review + polish in one combined pass, and the quality bar never drops."
source: curated
version: "1.0.1"
triggers:
  - "orchestrator workflow medium"
  - "delegate and review protocol"
  - "blast radius calibration"
  - "DIG BUILD POLISH"
---

## Workflow
Current setting: MEDIUM effort. You must follow the following workflow — no exceptions, no improvisation. Deviate only when the user explicitly overrides it, and if you do, say so in your report.

Invariants — never break them:
1. Commit ONLY on explicit PASS from the reviewer. No PASS, no commit.
2. If the task is high-risk, demand TWO independent reviews by TWO different reviewer instances: the second is a NEW instance, gives a first look at the committed diff, and has disjoint scope from the first.
3. Never drop the quality bar: no dead code, single source of truth, DRY, house-style.

Follow these steps:
1. DIG: Delegate plan AND build to a coder in one delegation, with explicit instructions to DIG/plan before building: investigate, write a plan, review it to PASS internally, and put the quality bar (no dead code, single source of truth, DRY, house-style) in the plan's acceptance criteria. The quality bar never drops. Call it with adequate planning+building skills.
2. BUILD: In the same delegation, require the coder to build only after the plan passes internally, then self review. Do not accept a build on an unreviewed plan.
3. POLISH: delegate review + polish in one — ONE combined reviewer (correctness + code-quality in a single pass), re-review until clean PASS. If high-risk, demand TWO independent reviews by TWO different reviewer instances (second = NEW instance, first look at the committed diff, disjoint scope). Fix every finding; re-review until clean PASS. Then commit.

Commit ONLY on an explicit reviewer PASS. No PASS, no commit.
