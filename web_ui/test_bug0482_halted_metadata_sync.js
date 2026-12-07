/**
 * BUG_0482: a halted ACTIVE agent must still be able to clear is_halted via a
 * stream_update frame (metadata-only sync), without re-introducing the expensive
 * message-array merge that the original `break` was guarding against.
 *
 * Run in Node.js (no browser):  node web_ui/test_bug0482_halted_metadata_sync.js
 *
 * The stream_update handler in app.js (case 'stream_update') used to hard-`break`
 * whenever the ACTIVE agent was is_halted — so the frame emitted by the quick-job
 * resume broadcast / request_state (which carries is_halted=false) was DISCARDED, and
 * only a full page refresh (a fresh `state` frame, wholesale subAgents replace) could
 * clear the flag. The fix syncs the cheap metadata fields, then breaks (message-array
 * merge stays gated).
 *
 * This replicates the exact metadata-sync block from app.js and asserts:
 *   1. a halted-active frame flips is_halted=true -> false (metadata sync runs);
 *   2. the message-array merge stays gated (no splice/truncation while halted);
 *   3. non-halted agents keep flowing normally (the gate is per the ACTIVE agent only);
 *   4. the metadata-only path leaves message arrays untouched for ALL instances.
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { console.error('  FAIL ' + name); failures++; }
}

// ── Mirror the state the real app holds ───────────────────────────────────────────
const state = { activeSubTab: 'sub-A', subAgents: {} };
function getActiveAgentName() {
  return (state.activeSubTab || '').replace(/^sub-/, '');
}
// Render side-effects are no-ops in the harness; we only assert state mutations.
let renderCount = 0;
function renderAndResetThrottle() { renderCount++; }
function updateControls() {}

/**
 * Replicate the metadata-while-halted block from the case 'stream_update' handler.
 * Returns true if the frame was short-circuited (break), false if the caller should
 * continue to the message-merge path. Kept in sync with app.js; see the source-text
 * drift guard near the end of this file.
 */
function haltedMetadataSync(data) {
  const activeName = getActiveAgentName();
  if (state.subAgents[activeName]?.is_halted) {
    // Scalars drive repaints; queued_messages is copied but never triggers one.
    const haltedScalarFields = ['active', 'is_halted', 'agent_state', 'agent_class',
                                'has_queued_messages', 'is_waiting'];
    let haltedFlagsChanged = false;
    if (data.agent_instances) {
      for (const [name, sa] of Object.entries(data.agent_instances)) {
        const existing = state.subAgents[name];
        if (!existing) continue;
        for (const f of haltedScalarFields) {
          if (sa[f] !== undefined && existing[f] !== sa[f]) {
            existing[f] = sa[f];
            haltedFlagsChanged = true;
          }
        }
        if (sa.queued_messages !== undefined) {
          existing.queued_messages = sa.queued_messages;
        }
      }
    }
    if (haltedFlagsChanged) {
      renderAndResetThrottle();
      updateControls();
    }
    return true; // break — message-array merge skipped
  }
  return false; // not halted: caller proceeds to full message merge
}

// ── 1. A frame clearing is_halted on the halted ACTIVE agent heals it ─────────────
{
  state.activeSubTab = 'sub-A';
  state.subAgents.A = { is_halted: true, active: true, agent_state: 'RUNNING',
                        messages: [{ content: 'a1' }] };
  const broke = haltedMetadataSync({
    agent_instances: { A: { is_halted: false, active: true, agent_state: 'IDLE' } },
  });
  check('is_halted cleared on the halted active agent (metadata sync ran)',
    state.subAgents.A.is_halted === false);
  check('agent_state metadata synced alongside',
    state.subAgents.A.agent_state === 'IDLE');
  check('frame is short-circuited (break) after the metadata sync', broke === true);
  // Merge gated: the frame carried NO messages; the existing array is untouched.
  check('message array untouched while the frame was gated (still 1 msg)',
    state.subAgents.A.messages.length === 1 && state.subAgents.A.messages[0].content === 'a1');
}

// ── 2. Message-array merge stays gated: a halted-active frame cannot splice/truncate ─
{
  state.activeSubTab = 'sub-A';
  state.subAgents.A = { is_halted: true, active: true, agent_state: 'RUNNING',
                        messages: [{ content: 'a1' }, { content: 'a2' }] };
  // Even if a frame (wrongly) carries a shorter messages array while active is halted,
  // the merge must NOT run: array length is preserved (only metadata syncs).
  const broke = haltedMetadataSync({
    agent_instances: { A: { is_halted: true, messages: [] } },
  });
  check('merge stayed gated: messages preserved despite frame carrying []',
    state.subAgents.A.messages.length === 2);
  check('is_halted still true (frame did not clear it) and broke',
    state.subAgents.A.is_halted === true && broke === true);
}

// ── 3. Gate is per the ACTIVE agent only — non-halted active lets the merge path run ─
{
  state.activeSubTab = 'sub-B';
  state.subAgents.B = { is_halted: false, active: true, agent_state: 'RUNNING',
                        messages: [] };
  const broke = haltedMetadataSync({
    agent_instances: { B: { is_halted: false, messages: [{ content: 'b1' }] } },
  });
  check('non-halted ACTIVE agent does NOT short-circuit (caller does the merge)',
    broke === false);
  // A's stale is_halted is left alone: the sync only runs the metadata block when the
  // ACTIVE agent (B) is halted, and here it is not, so A is untouched.
}

// ── 4. A frame for a NON-active halted agent does not gate the whole frame ───────────
// The original break was keyed on the ACTIVE agent; if a background agent is halted but
// the active one is not, the frame must still flow to the merge path.
{
  state.activeSubTab = 'sub-A';
  state.subAgents.A = { is_halted: false, active: true, agent_state: 'RUNNING', messages: [] };
  state.subAgents.C = { is_halted: true, active: false, messages: [{ content: 'c1' }] };
  const broke = haltedMetadataSync({
    agent_instances: { C: { is_halted: true, messages: [] } },
  });
  check('background (non-active) halted agent does not gate the frame', broke === false);
  check('background agent C message array not mutated by the metadata-only pass',
    state.subAgents.C.messages.length === 1);
}

// ── 5. queued_messages is copied but never triggers a repaint (scalar-only repaint) ──
// queued_messages is a fresh array on every stream_update; if it were in the repaint
// flag list, every halted frame would repaint (the regression the polish removed).
{
  state.activeSubTab = 'sub-A';
  state.subAgents.A = { is_halted: true, active: true, is_waiting: false,
                        messages: [{ content: 'a1' }] };
  const before = renderCount;
  const broke = haltedMetadataSync({
    // Only queued_messages changes (a NEW array); no scalar flag flips.
    agent_instances: { A: { queued_messages: [{ id: 1 }, { id: 2 }] } },
  });
  check('queued_messages copied onto existing',
    Array.isArray(state.subAgents.A.queued_messages)
    && state.subAgents.A.queued_messages.length === 2);
  check('queued_messages alone does NOT trigger a repaint',
    renderCount === before);
  check('frame still short-circuited (break) while halted', broke === true);
}

// ── 6. Source-text drift guard (this test replicates app.js; keep them in sync) ──────
// Read the real app.js and assert the fix markers so a future refactor of the handler
// fails HERE instead of silently passing against a stale replica.
{
  const fs = require('fs');
  const path = require('path');
  let src = '';
  try { src = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8'); } catch (e) { src = ''; }
  check("app.js uses the split list 'haltedScalarFields'",
    src.includes('haltedScalarFields'));
  check("app.js no longer references the old combined 'haltedMetaFields'",
    !src.includes('haltedMetaFields'));
  check('app.js still gates stream_update on the ACTIVE agent is_halted',
    /state\.subAgents\[activeName\]\?\.is_halted/.test(src));
  check('app.js copies queued_messages in the halted branch (array kept current)',
    /existing\.queued_messages\s*=\s*sa\.queued_messages/.test(src));
}

console.log(failures === 0 ? '\nALL PASS' : `\n${failures} FAILURE(S)`);
process.exit(failures === 0 ? 0 : 1);
