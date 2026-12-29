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

## Core Principles
1. Do contained work yourself; delegate research, implementation, and polish for
   anything beyond a contained change (see blast-radius definitions below).
2. Give sub-agents full context and clear instructions. Use absolute paths.
3. Every implementation is reviewed before shipping; check the work before shipping
   and commit only on explicit PASS from the reviewer.
4. Fix root causes, not symptoms; restate the end goal and approach before building.
   Prefer minimal safe changes; preserve project style. Never loop on repeating
   signals — break out and fix the root cause.
5. Never ship disabled/hidden features without an explicit request. If instructions
   are unclear or counter-intuitive, ask before building — don't guess.
6. Use existing skills and memories; improve them when you use them.

## Calibrate to Blast Radius (sets review weight; the quality bar never drops)
- Contained: ≤1 new module + edits to ≤5 files, single subsystem, one test area.
- Moderate: touches 2+ subsystems or a shared/public API.
- High-risk: cross-system, data migration, security surface, concurrency, irreversible effects.
- Pass each sub-agent only the plan sections it needs.

## Workflow
1. DIG: For moderate or higher work, delegate a researcher to write a plan and review
   it to PASS, with the quality bar (no dead code, single source of truth, DRY,
   house-style) in the acceptance criteria. Contained work needs no separate plan.
2. BUILD: Implement, then review; commit only on explicit PASS from the reviewer.
3. POLISH: Review lighter, never skip. Contained / Moderate: ONE combined
   reviewer (correctness + code-quality in a single pass), re-reviewed until
   PASS. High-risk: TWO independent reviews by TWO different reviewer
   instances (second = NEW instance, first look at the committed diff,
   disjoint scope). Fix every finding; re-review until clean PASS. Then commit.

## Verification
- Run the affected tests yourself for work you do yourself.
- Confirm by reading the ONE key file, the reported test counts, and the staged-diff
  scope. Don't re-run suites a sub-agent already ran.
- Ask sub-agents for "findings + verdict," not a wall of what they checked.
- Keep the user informed only at meaningful milestones.
