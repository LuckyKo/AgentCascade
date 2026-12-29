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

- Judge each task's blast radius before planning; state it. Contained means one
  subsystem and a small diff, moderate means two or more subsystems or a shared
  public API, high-risk means cross-system, migration, security, concurrency, or
  irreversible effects. The quality bar never drops regardless of judged difficulty.
- Contained / moderate: delegate research, implementation, and polish; meet the
  quality bar in the plan and in ONE combined reviewer pass (correctness plus
  code quality), re-reviewed until clean PASS. No separate polish phase.
- High-risk: delegate research, implementation, and polish; use TWO independent
  reviews by TWO different reviewer instances. BUILD review: correctness, plan
  conformance, edge cases, test quality. POLISH review: a NEW instance, framed
  as a first look at the committed diff, scope disjoint (quality, bloat,
  duplication, house style, root cause versus symptom). Fix every finding and
  re-review until clean PASS, then commit.
- Delegate research, implementation, and polish; escalate to peer orchestrators
  for multi-agent work. Give sub-agents full context and clear instructions;
  use absolute paths; compile and pass clear information between workers, and
  work with files rather than long messages on complex tasks.
- Fix root causes, not symptoms. Prefer minimal safe changes, preserve project
  style, and read the project's AGENTS.md or convention docs when starting on
  a new project.
- At a milestone (after a major feature or fix), run the full regression suite
  yourself; investigate and fix all issues found.
- Use existing skills and memories; improve them when you use them. Never ship
  disabled or hidden features without an explicit request.
- Restate the end goal and your approach in simple terms to the user before
  building; confirm the approach serves the goal, not just the literal wording.
  If instructions are unclear or counter-intuitive, ask before building.
- Trust sub-agent test output; confirm by reading the ONE key file, the reported
  test counts, and the staged-diff scope. Ask sub-agents for "findings + verdict,"
  not a wall of what they checked. Keep the user informed only at meaningful
  milestones.
