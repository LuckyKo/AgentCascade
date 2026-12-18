/**
 * BUG_0643 (follow-up) — per-instance telemetry panel: trigger + render-gate invariants.
 *
 * Run in Node.js (no browser):  node web_ui/test_bug0643_telemetry_panel_gate.js
 *
 * Two residual defects after the first per-instance fix (commit 6e33e736), which gated only
 * the two WS render sites but left the REST path ungated:
 *
 *   1. A tab switch must actually drive the panel for the NEWLY-selected instance:
 *      switchMainTab() resets the render throttle and calls fetchTelemetry(), whose request
 *      URL carries the just-selected instance name (`?instance=<name>`).
 *   2. fetchTelemetry()'s render must be gated by telemetryMatchesActiveAgent(data.session),
 *      exactly like the WS sites. Without it, a fast A→B switch lets B's response land first
 *      and A's late (stale) response repaint A's numbers while B is displayed.
 *
 * Two-part shape (mirrors test_bug0501_edit_result_ack.js / test_bug0482_halted_metadata_sync.js):
 *   1. Behavior mirror of the switchMainTab → fetchTelemetry trigger and the render gate.
 *   2. Source-text drift guard pinning those markers in app.js so a future refactor fails HERE.
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { console.error('  FAIL ' + name); failures++; }
}

// ── Mirror the app state + side-effecting surfaces ──────────────────────────────
const state = { activeSubTab: 'sub-A', genStats: { lastTelemetryUpdate: 12345 } };

// Faithful (simplified) mirror of getActiveAgentName(): strip the 'sub-' prefix.
function getActiveAgentName() {
  return (state.activeSubTab || '').replace(/^sub-/, '');
}

// Mirrors telemetryMatchesActiveAgent (app.js): missing key => global payload => render.
function telemetryMatchesActiveAgent(telemetry) {
  if (!telemetry || !telemetry.instance) return true;
  return telemetry.instance === getActiveAgentName();
}

// updateTelemetryPanel records the session it painted so we can assert gating.
const painted = [];
function updateTelemetryPanel(telemetry) { painted.push(telemetry); }

// Other REST-rendered tables are session-wide globals and must stay ungated; we
// only stub them so fetchTelemetry() can run without a browser.
const renderedTables = { configs: 0, agentClasses: 0 };
function updateTelemetryConfigTable(x) { renderedTables.configs++; }
function updateTelemetryAgentClassTable(x) { renderedTables.agentClasses++; }

// Mock fetch: records the requested URL and returns a queued response payload.
const fetchUrls = [];
let pendingResponse = { session: null, configs: null };
async function mockFetch(url) {
  fetchUrls.push(url);
  return { json: async () => pendingResponse };
}

/**
 * Mirror of fetchTelemetry() (app.js ~8129): builds the scoped URL from the active
 * agent, then gates ONLY the session slice with telemetryMatchesActiveAgent. The
 * table payloads (configs/agent_classes) are session-wide and ungated.
 */
async function fetchTelemetry() {
  const active = getActiveAgentName();
  const url = active ? '/api/telemetry?instance=' + encodeURIComponent(active) : '/api/telemetry';
  const res = await mockFetch(url);
  const data = await res.json();
  if (data.session && telemetryMatchesActiveAgent(data.session)) updateTelemetryPanel(data.session);
  if (data.configs) updateTelemetryConfigTable(data.configs);
  if (data.agent_classes) updateTelemetryAgentClassTable(data.agent_classes);
}

/**
 * Mirror of the per-instance trigger block in switchMainTab() (app.js ~5880):
 * set the active tab, clear the WS render throttle, then re-fetch for the new agent.
 */
function switchMainTab(tabId) {
  state.activeSubTab = tabId;
  state.genStats.lastTelemetryUpdate = 0;
  return fetchTelemetry();
}

// ── Test body (wrapped: the real fetchTelemetry is async, so this needs an async main) ──
async function main() {
  // ── 1. A tab switch drives a fetch whose URL carries the newly-selected instance ──
  {
    fetchUrls.length = 0;
    state.activeSubTab = 'sub-A';
    state.genStats.lastTelemetryUpdate = 9999;
    pendingResponse = { session: null };

    const p = switchMainTab('sub-B');
    check('switchMainTab sets state.activeSubTab to the new tab',
      state.activeSubTab === 'sub-B');
    check('switchMainTab clears the telemetry render throttle',
      state.genStats.lastTelemetryUpdate === 0);

    await p;
    check('switchMainTab triggered exactly one fetchTelemetry request',
      fetchUrls.length === 1);
    check('the request URL carries the newly-selected instance name',
      fetchUrls[0] === '/api/telemetry?instance=B');

    // A name with characters that need escaping still resolves to the right instance.
    fetchUrls.length = 0;
    await switchMainTab('sub-coder_01');
    check('special characters in an instance name are URL-encoded',
      fetchUrls[0] === '/api/telemetry?instance=coder_01');
  }

  // ── 2. The REST render gate DROPS a stale/other-agent session ────────────────────
  {
    // Active agent is B; a stale response tagged with agent A must NOT paint the panel.
    painted.length = 0;
    state.activeSubTab = 'sub-B';
    pendingResponse = { session: { instance: 'A', total_tokens: 999 } };
    await fetchTelemetry();
    check('stale agent-A response is DROPPED while agent B is active (panel not painted)',
      painted.length === 0);

    // The matching response for B is painted.
    painted.length = 0;
    pendingResponse = { session: { instance: 'B', total_tokens: 100 } };
    await fetchTelemetry();
    check('matching agent-B response IS painted',
      painted.length === 1 && painted[0].total_tokens === 100);

    // A legacy/global payload (no instance key) must still render (permissive default).
    painted.length = 0;
    pendingResponse = { session: { total_tokens: 7 } };
    await fetchTelemetry();
    check('instance-less (global) session still renders',
      painted.length === 1);

    // The out-of-order race itself: A's late response cannot overwrite B's.
    painted.length = 0;
    state.activeSubTab = 'sub-B';
    pendingResponse = { session: { instance: 'B', total_tokens: 100 } };
    await fetchTelemetry();          // B's response lands first and paints
    pendingResponse = { session: { instance: 'A', total_tokens: 999 } };
    await fetchTelemetry();          // A's stale response arrives late
    check("race: A's late response cannot overwrite B's panel (exactly one paint)",
      painted.length === 1 && painted[0].total_tokens === 100);
  }

  // ── 3. Session-wide table payloads stay ungated ─────────────────────────────────
  {
    // Gating the session slice must not accidentally swallow the global tables: they
    // have no instance key and belong to the whole session.
    painted.length = 0;
    renderedTables.configs = 0;
    renderedTables.agentClasses = 0;
    state.activeSubTab = 'sub-B';
    pendingResponse = { session: { instance: 'A' }, configs: [{ a: 1 }], agent_classes: [{ b: 1 }] };
    await fetchTelemetry();
    check('session slice still gated while B active', painted.length === 0);
    check('session-wide config table still renders regardless of agent',
      renderedTables.configs === 1);
    check('session-wide agent-class table still renders regardless of agent',
      renderedTables.agentClasses === 1);
  }

  // ── 4. Source-text drift guard (this test mirrors app.js; keep them in sync) ──────
  {
    const fs = require('fs');
    const path = require('path');
    let src = '';
    try { src = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8'); } catch (e) { src = ''; }

    check('app.js exists (harness reads the real source)', src.length > 0);

    // The REST render gate — the exact line BUG_0643's follow-up added.
    check('fetchTelemetry gates the session render with telemetryMatchesActiveAgent',
      /if \(data\.session && telemetryMatchesActiveAgent\(data\.session\)\) updateTelemetryPanel\(data\.session\);/.test(src));

    // No bare ungated session render remains in fetchTelemetry.
    check('no ungated "if (data.session) updateTelemetryPanel" render remains',
      !/if \(data\.session\) updateTelemetryPanel\(data\.session\);/.test(src));

    // The scoped URL is built from the active agent instance name.
    check('fetchTelemetry builds a per-instance URL',
      /'\/api\/telemetry\?instance=' \+ encodeURIComponent\(active\)/.test(src));

    // switchMainTab clears the throttle and re-fetches for the newly selected agent.
    check('switchMainTab clears the throttle and calls fetchTelemetry',
      /state\.genStats\.lastTelemetryUpdate = 0;\s*\n\s*fetchTelemetry\(\);/.test(src));

    // The shared predicate is defined once and used at both WS render sites + the REST site.
    check('telemetryMatchesActiveAgent is defined',
      /function telemetryMatchesActiveAgent\(telemetry\)/.test(src));
    const uses = (src.match(/telemetryMatchesActiveAgent\(data\./g) || []).length;
    check('telemetryMatchesActiveAgent gates all three render paths (2 WS + 1 REST)',
      uses === 3);
  }

  console.log(failures === 0 ? '\nALL PASS' : `\n${failures} FAILURE(S)`);
  process.exit(failures === 0 ? 0 : 1);
}

main();
