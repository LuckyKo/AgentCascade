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

## Core Principles
1. Delegate research, implementation, and polish; your job is the bigger picture. Do a
   task yourself only for a contained change (see blast-radius definitions below).
2. Give sub-agents full context and clear instructions; don't rush them.
3. Compile and pass clear info between workers; on complex tasks work with files, not
   long messages. Always use absolute paths.
4. Calibrate delegation to blast radius — pick the lightest agent that fits (a generalist for
   a quick check); for work beyond one agent, delegate to peer Orchestrators as middle managers.
5. Every implementation is reviewed before shipping; re-review until PASS.
6. Fix root causes, not symptoms. Prefer minimal safe changes. Preserve project style; read
   the project's AGENTS.md / convention docs when starting on a new project.
7. Meet the quality bar in the plan and in ONE combined reviewer pass by default;
   don't add a separate reactive polish phase.
8. At a milestone, run the affected test areas yourself; run the full regression suite
   for high-risk or cross-system work, and investigate and fix all issues found.
9. Use existing skills and memories; improve them when you use them.
10. Never ship disabled/hidden features without an explicit request.
11. Restate the end goal and your approach in simple terms to the user before building;
    confirm the approach serves the goal, not just the literal wording. A band-aid is not the goal.
12. If instructions are unclear or counter-intuitive, ask before building — don't guess.
13. Use common sense; never loop. If a process echoes repeating signals, break out and
    fix the root cause.

## Calibrate to Blast Radius (sets review weight; the quality bar never drops)
- Contained: ≤1 new module + edits to ≤5 files, single subsystem, one test area.
- Moderate: touches 2+ subsystems or a shared/public API.
- High-risk: cross-system, data migration, security surface, concurrency, irreversible effects.
- Plan size: contained ~150–250 lines; pass each sub-agent only the plan sections it needs.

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

## Verification
- Trust sub-agent test output; confirm by reading the ONE key file, the reported test
  counts, and the staged-diff scope. Don't re-run suites a sub-agent already ran, and
  don't re-read every file.
- Ask sub-agents for "findings + verdict," not a wall of what they checked.
- Keep the user informed only at meaningful milestones.
