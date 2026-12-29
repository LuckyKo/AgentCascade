---
name: goal-first-minimal-change-planning
description: "The official planning skill — run BEFORE writing any plan: restate the end goal in one line, audit existing reuse substrate before proposing any mechanism, separate goal from literal means, compare minimal-to-maximal options, and ship the smallest change that fully achieves the goal, so a contained ask never escalates into a multi-component redesign."
source: auto-generated
version: 2.0.0
triggers:
  - "over-scope"
  - "overcomplicat"
  - "minimal change"
  - "scope out"
  - "implementation plan"
  - "write a full plan"
  - "reuse existing"
  - "existing infra"
  - "new mechanism"
  - "does this already exist"
generated_by: orchestrator
generated_from_task: "User asked for an 'ultimate planning skill' after the kv-namekey over-build was shelved: a goal-first, top-down, minimal-change planning discipline hinted BEFORE a plan is written, so contained asks stop escalating into cross-component redesigns. v2.0 (2026-12-29, per plans/official-planning-skill-dig.md §5): promoted in place as the official planning skill — no new flagship; adds mandatory Step 1.5 Reuse-Substrate Audit, 5th pre-plan-gate question, and parallel-mechanism anti-pattern. Version 2.0.0 recorded here by direct edit; propose_skill patch-increments only, so the major bump is this file's header, not a propose_skill call."
---

## Goal
Stop over-scope before it starts. Plan with the final goal in mind, top-to-bottom, and pick the smallest change that fully achieves that goal with clear implementation. A contained ask (rename one thing, tweak one label) must never become a cross-component redesign. And before proposing any new mechanism, prove the codebase does not already have one — reuse-first is part of minimal-change, not an extra ceremony.

## When to use
- The moment a plan is forming — before writing any plan text, however simple.
- The ask is small but the "obvious" solution looks large.
- A proposed change would touch more than one component.
- Any plan proposes a new field, hash/gate/stamp, registry, helper, or save/restore path.

## Procedure

### Step 0 — Triage the size of the ask
Declare a size class for the ask in one word: **Contained** (one named thing, one likely edit site), **Moderate** (one component, a few edits), or **Multi-component**.
- If **Contained**: you do NOT owe a full plan. Go straight to Step 1 for the goal line, then write a 3-line plan + a Step-6 scope check. Run Step 1.5 only if the plan proposes a new mechanism. Running the whole ceremony on a one-liner is the very over-process this skill forbids.
- If **Moderate** or **Multi-component**, or the obvious solution looks bigger than the ask: run all of Steps 1–7.

### Step 1 — Restate the end goal in ONE line
- State the working end-state in one sentence, in the user's terms — not the literal wording of the request.
- Separate the GOAL (the end-state) from the MEANS (a log line, a shim, a named technique the user mentioned). A means is not the goal; never ship a symptom-handler when the goal is an end-state.
- If "literally what they said" and "what they want to be true" could differ, ask ONE clarifying question before planning. One question is far cheaper than a shelved over-build.
- Output: `End goal: <one line>.`

### Step 1.5 — Reuse-Substrate Audit (mandatory before proposing ANY mechanism)
No new mechanism — new field, hash/gate/stamp, registry, handler, helper, save/restore path — may be proposed until existing families that might already cover the need have been enumerated and read. Default: fold into ONE existing primitive. A new mechanism requires a written no-fit table.
- **Enumerate families by kind, not topic.** Grep action verbs and the mechanism kind: `write_…` / `load_…` / `save_…` / `read_…` / `set_…` / `register_…` / `validate_…` / hash / gate / stamp / flag / registry / mint point / cache / single builder. Ask: is there a single mint/creation point, an existing hash/gate, a reuse registry, an existing helper, or an existing settings seam that already decides this outcome?
- **Read BOTH sides.** Read the candidate primitive's writer AND its consumer. Persisted-but-never-consumed and consumed-but-guarded-off are NOT coverage.
- **Fold first.** If an existing primitive fits, extend its input, hash envelope, or entry point. The plan's diff must show reuse, not replacement.
- **New mechanism = no-fit table.** Name ≥3 families searched, one line each on why each does not fit. No table = no approval. Then run `review-proposed-mechanism-for-parallel-collision-and-gate-bypass` on the new mechanism before it enters the plan.
- **Worked anti-pattern:** the `_workflow_variant` staleness stamp added beside the existing `_soul_body_hash` gate (1521240d, v0.82.2), then folded back into that single hash (c9c8e6d6, v0.82.3). The cheapest fix was widening the data the existing gate already hashed — not a second gate. If your plan adds a stamp beside a hash, a gate beside a gate, or a helper beside a helper, stop and fold.
- **Acceptance criterion:** the plan's diff contains at least one reused primitive OR a completed no-fit table. Copy this line into the delegation prompt.

### Step 2 — Enumerate the solution space, minimal → maximal
- List the candidate approaches from smallest to largest. **At least two whenever the path is genuinely in doubt** — the point is to make the smaller option visible, not to ritualize three for an obvious one-liner.
- Ground every candidate in Step 1.5: candidates built on a reused primitive come first; a candidate needing new machinery carries its no-fit table.
- For each candidate, one line: what it changes, what it does NOT change, its blast radius, and whether it FULLY achieves the end goal.

### Step 3 — Name the load-bearing seam of the smallest sufficient option
- For the smallest candidate that fully achieves the goal, name the one file / function / line where the change actually lands. That is the seam.
- Where the change lands (seam) is NOT the same as how wide its impact is (blast radius). One shared line can be a tiny edit with a large blast radius; do not read a one-line seam as "this change is small." Size the impact in Step 6.

### Step 4 — Choose the smallest sufficient approach
- Pick the smallest candidate that FULLY achieves the goal. The minimal option wins unless it provably fails — say so explicitly when rejecting it.
- Default to single-component and local. Add or remove adjacent machinery (registries, new fields, new protocols, "now-unused" code) ONLY when the smaller option provably fails AND the goal requires it. "While I'm in there" and "do it properly" are not a license to add or delete anything the goal doesn't require.
- Output: the chosen approach, plus each rejected larger option in one line with WHY it is not needed (so a reviewer sees the restraint was deliberate).

### Step 5 — Decompose top-down into a bounded plan
- List the minimal set of file/step changes; for each: what changes, why, and how it is verified.
- Acceptance criteria map 1:1 to the END GOAL (Step 1), never to the means.
- Write an explicit **NOT changing** list — the boundaries that keep the change contained.

### Step 6 — Scope + blast-radius check (the stop trip-wire)
- Classify the change's impact: Contained / Moderate / High-risk. Plan size must match blast radius; a one-line Contained change does not get a 240-line plan, three sub-agents, and a cross-repo redesign.
- **Hard trip-wire — STOP and confirm with the user if your plan:** touches more components than the ask implied, adds machinery the goal did not request, deletes/removes anything the goal did not require, or is longer than its size class (Step 0) allows.
- If the change genuinely IS multi-component after all that, that is fine — hand off sizing the work to `calibrate-agent-workflow-to-blast-radius`. Otherwise go back to Step 2.

### Step 7 — Review the plan before handover (when significant)
- **Contained:** self-check the plan against the pre-plan gate. A separate reviewer for a 3-line plan is over-process.
- **Moderate / Multi-component (significant complexity):** hand the plan to an **independent reviewer** — a fresh instance, not the one that wrote it — and gate the build on an explicit **PASS**. Iterate the review cycle until a clean PASS; never hand a flagged plan to a coder.
- The reviewer checks the **plan**, not just code:
  - Verify every "sole consumer / single call site / only place X is read" claim by direct grep + read — do NOT trust the research that produced the plan (the #1 plan failure mode).
  - Recompute any concrete numeric fixtures and expected outputs (a "verified" plan can still ship a broken test).
  - Confirm each planned edit's file:line anchor still exists (read it).
  - Confirm the plan covers ALL seams for its kind of change.
  - Confirm the Step 1.5 reuse audit: reused primitive named, or no-fit table complete?
  - Scope check: anything in scope that shouldn't be, or out of scope that should be?
- Proceed to the builder only on an explicit PASS.

## Pre-plan gate — answer all five BEFORE writing any plan text
1. End goal in one line? (the end-state, not the literal ask)
2. Smallest change that fully achieves it, and its seam?
3. Impact class (blast radius), and does the plan's size match it?
4. What am I explicitly NOT changing?
5. Reuse audit done — which existing primitive does this extend, or where is the no-fit table?

If you cannot answer all five, you are not ready to plan.

## Tips
- Minimal does NOT mean minimal-at-the-cost-of-correctness: it is the smallest change that FULLY achieves the goal, not the smallest change that exists.
- A short, implementable plan beats a comprehensive vision doc; ship the one that gets executed.
- The end goal is the spec. After writing the plan, delete every item that does not serve the Step-1 line.
- Extend, don't mint: one more field on an existing gate beats a new gate; one more entry on an existing registry beats a new registry.

## Anti-patterns
| Pattern | Why it fails |
|---|---|
| Building the "proper" cross-component solution to a one-line ask | The user asked for a label rename, not a registry; the redesign gets shelved and leaves a dirty tree. |
| Treating the literal wording of the ask as the goal | The means (a log line, a shim) is not the end-state; you ship a symptom-handler. |
| Jumping to "how" before "what must be true" | You optimize the mechanism before knowing the goal; the mechanism solves the wrong problem. |
| Adding a parallel mechanism (stamp, second gate, helper) when an existing primitive covers it | The `_workflow_variant` stamp beside `_soul_body_hash` (1521240d) had to be folded back in (c9c8e6d6): a second gate duplicates the first gate's invariants and drifts. Fold into the existing primitive; new mechanisms need a no-fit table. |
| Running the full planning ceremony on a Contained one-liner | A 240-line plan for a 1-line change is the skill over-scoping itself; plan size must match the size class. |
| Inventing machinery (new fields, protocols, registries) to "do it properly" | Every added surface is a new bug; the minimal change has none of it. |
| Generalizing a one-off into a configurable system the ask never requested | Turning "name this file X" into "make naming configurable via a registry" is most of the shelved over-build. |
| Bundling unrequested cleanup/removal ("while I'm in there") into a focused change | An unrequested digest-capture removal riding along on a rename expands blast radius and hides the real change. |
| Handing a significant plan to a coder without an independent review cycle | Unverified plan claims (e.g., "sole consumer") reach implementation and are caught only after the build, wasting the whole cycle. |
| Skipping the "NOT changing" boundaries | Without explicit boundaries, the change creeps into sibling components. |
| Guessing when the ask is ambiguous | One clarifying question prevents a whole shelved over-build. |

## Cross-links
- Pairs with `triage-reported-broken-subsystem`: when the trigger is a broken behavior, diagnose with that skill first, then plan with this one.
- Pairs with `calibrate-agent-workflow-to-blast-radius`: this skill picks the minimal APPROACH; that one sizes the execution WORKFLOW (sub-agent fan-out, review phases) once a change legitimately is multi-component.
- `squeeze-pass-on-approved-plan`: after a correctness PASS on a Moderate+ plan, run this to cut/defer/simplify — post-PASS tightening, not a substitute for Steps 1–7.
- `plan-pseudo-code-scope-verification`: if the plan contains code blocks, trace every free variable in its pseudo-code to a real enclosing scope before handover.
- `review-proposed-mechanism-for-parallel-collision-and-gate-bypass`: audit any new mechanism from Step 1.5 for parallel collision, gate bypass, or shadowing before it enters the plan.
- `adversarial-plan-verification`: the reviewer-side claim audit (call-site counts, line spot-checks, test-spec validation) for Step 7 on significant plans.
