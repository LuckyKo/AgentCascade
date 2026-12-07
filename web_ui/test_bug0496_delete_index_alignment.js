/**
 * BUG_0496 — client-side delete-path invariants.
 *
 * Run in Node.js (no browser):  node web_ui/test_bug0496_delete_index_alignment.js
 *
 * The ticket's complaint was a SILENT no-op: some messages delete, others "refuse". The
 * DIG pinned the root cause to the server (identity key drift). Two client-side properties
 * still must hold and were never covered by a test:
 *   1. The 🗑️ onclick on bubble `i` sends delete_messages with indices:[i] and the correct
 *      instance_name — for a SYSTEM-role and a tool/function message (proves the client does
 *      not accidentally skip or misindex those roles).
 *   2. A refused delete (server delete_result with refused>0) produces a VISIBLE notice, not
 *      a silent reappear.
 *   3. Ghost messages (browser-only, painted by paintGhostMessages via textContent) must NOT
 *      be able to send a bogus index into the real message array.
 *
 * Like the sibling test_bug0482 file, this replicates the relevant app.js logic and pins the
 * source text with a drift guard so a future refactor fails HERE, not against a stale replica.
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { console.error('  FAIL ' + name); failures++; }
}

// ── Mirror the client state + send()/toast surfaces ────────────────────────────────
const state = { subAgents: {} };
const sent = [];
function send(msg) { sent.push(msg); }
const toasts = [];
function showInSystemToastBar(text) { toasts.push(text); }

/**
 * Faithful mirror of deleteMessage() from app.js (see `function deleteMessage`).
 * Kept in sync with app.js by the source-text drift guard near the end.
 */
function deleteMessage(index, instanceName = null) {
  const msgs = state.subAgents[instanceName] ? state.subAgents[instanceName].messages : [];
  const msg = msgs[index];
  if (!msg) return;

  const indicesToDelete = [index];
  if (msg.function_call && index + 1 < msgs.length && msgs[index + 1].role === 'function') {
    indicesToDelete.push(index + 1);
  }
  if (msg.role === 'function' && index - 1 >= 0 && msgs[index - 1].function_call) {
    indicesToDelete.push(index - 1);
  }
  send({ type: 'delete_messages', indices: [...new Set(indicesToDelete)], instance_name: instanceName });
}

/**
 * Faithful mirror of the new `case 'delete_result'` handler from app.js: a refused delete
 * surfaces a visible toast.
 */
function handleDeleteResult(data) {
  if (data.refused) {
    showInSystemToastBar(`⚠️ Could not delete ${data.refused} message(s): ${data.reason || 'not deletable here'}`);
  }
}

// ── 1. Bubble click sends indices:[i] + correct instance_name for system & tool msgs ──
{
  state.subAgents.A = { messages: [
    { role: 'system', content: 'sys prompt' },                       // 0 — system role
    { role: 'user', content: 'hello' },                              // 1
    { role: 'assistant', content: 'call', function_call: { name: 'x' } }, // 2 — fn_call
    { role: 'function', content: 'result' },                         // 3 — tool/function role
  ] };

  // Simulate the 🗑️ onclick that createMessageEl attaches: deleteMessage(index, instName).
  sent.length = 0;
  // (system-role bubble, index 0)
  deleteMessage(0, 'A');
  const sysReq = sent[0];
  check('system-role bubble 0 send is not skipped', sysReq && sysReq.type === 'delete_messages');
  check('system-role bubble 0 sends indices:[0]', JSON.stringify(sysReq.indices) === '[0]');
  check('system-role bubble 0 sends instance_name A', sysReq.instance_name === 'A');

  // (tool/function-role bubble, index 3) — mirror also pulls in the preceding function_call (2).
  sent.length = 0;
  deleteMessage(3, 'A');
  const fnReq = sent[0];
  check('tool/function bubble 3 send is not skipped', fnReq && fnReq.type === 'delete_messages');
  check('tool/function bubble 3 index present (no misindex/skip)', fnReq.indices.includes(3));
  check('tool/function bubble 3 sends instance_name A', fnReq.instance_name === 'A');
}

// ── 2. A refused delete_result produces a VISIBLE notice (no silent reappear) ─────
{
  toasts.length = 0;
  handleDeleteResult({ type: 'delete_result', instance_name: 'A', deleted: 0, refused: 1,
                       reason: 'cannot delete while generating' });
  check('refused delete surfaces a visible toast', toasts.length === 1 && /Could not delete 1/.test(toasts[0]));
  check('refused toast carries the server reason', toasts[0].includes('cannot delete while generating'));

  // A clean success (refused == 0) must NOT spam a toast.
  toasts.length = 0;
  handleDeleteResult({ type: 'delete_result', instance_name: 'A', deleted: 1, refused: 0, reason: '' });
  check('successful delete emits no refusal toast', toasts.length === 0);
}

// ── 3. Source-text drift guard (keep this replica in sync with app.js) ──────────────
{
  const fs = require('fs');
  const path = require('path');
  let src = '';
  try { src = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8'); } catch (e) { src = ''; }

  // The delete button must wire exactly this closure (single index + instance_name).
  check("app.js wires delBtn.onclick -> deleteMessage(index, instName)",
    src.includes("delBtn.onclick = (e) => { e.stopPropagation(); deleteMessage(index, instName); }"));
  check("app.js handles the delete_result frame",
    src.includes("case 'delete_result':"));
  check('app.js delete_result surfaces a refusal via showInSystemToastBar',
    /case 'delete_result':[\s\S]*?if \(data\.refused\)[\s\S]*?showInSystemToastBar/.test(src));
  check("app.js deleteMessage sends delete_messages with a deduped indices list",
    /send\(\{ type: 'delete_messages', indices: \[\.\.\.new Set\(indicesToDelete\)\], instance_name: instanceName \}\)/.test(src));

  // Ghost messages are painted via textContent and must NOT be able to call deleteMessage.
  const gStart = src.indexOf('function paintGhostMessages');
  const gEnd = src.indexOf('\nfunction ', gStart + 1);
  const ghostBody = gStart >= 0 ? src.slice(gStart, gEnd === -1 ? src.length : gEnd) : '';
  check('paintGhostMessages renders via textContent (XSS-safe, plain)',
    ghostBody.includes('textContent'));
  check('paintGhostMessages does NOT wire a deleteMessage call (ghosts are not server-deletable)',
    !ghostBody.includes('deleteMessage'));
}

console.log(failures === 0 ? '\nALL PASS' : `\n${failures} FAILURE(S)`);
process.exit(failures === 0 ? 0 : 1);
