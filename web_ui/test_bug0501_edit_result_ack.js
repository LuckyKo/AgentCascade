/**
 * BUG_0501 — client-side edit-result ack invariants.
 *
 * Run in Node.js (no browser):  node web_ui/test_bug0501_edit_result_ack.js
 *
 * Like the sibling BUG_0496 test, the ticket's complaint was a SILENT no-op: an edit that
 * could not be persisted server-side (target not on disk) left the bubble reverting with no
 * explanation. The fix is symmetric with delete: a server edit_result(applied:false) frame must
 * surface a VISIBLE notice; applied:true must not spam a toast (the state broadcast already
 * reflects a successful edit).
 *
 * Two-part shape (mirrors test_bug0496_delete_index_alignment.js):
 *   1. Behavior mirror of the app.js `case 'edit_result'` handler.
 *   2. Source-text drift guard pinning that handler in app.js so a future refactor fails HERE.
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { console.error('  FAIL ' + name); failures++; }
}

// ── Mirror the toast surface ───────────────────────────────────────────────────────
const toasts = [];
function showInSystemToastBar(text) { toasts.push(text); }

/**
 * Faithful mirror of the new `case 'edit_result'` handler from app.js: a failed edit surfaces
 * a visible toast; a successful edit does not. Kept in sync with app.js by the drift guard below.
 */
function handleEditResult(data) {
  if (data.applied === false) {
    showInSystemToastBar(`⚠️ Could not edit message: ${data.reason || 'not found on disk'}`);
  }
}

// ── 1. A failed edit_result produces a VISIBLE notice; a success does not ──────────
{
  toasts.length = 0;
  handleEditResult({ type: 'edit_result', instance_name: 'A', applied: false,
                     reason: 'target not found on disk (in-flight or drifted)' });
  check('failed edit surfaces a visible toast', toasts.length === 1 && /Could not edit message/.test(toasts[0]));
  check('failed toast carries the server reason', toasts[0].includes('target not found on disk'));

  // A successful edit must NOT toast (the state broadcast already reflects it).
  toasts.length = 0;
  handleEditResult({ type: 'edit_result', instance_name: 'A', applied: true, reason: '' });
  check('successful edit emits no toast', toasts.length === 0);
}

// ── 2. Source-text drift guard (keep this replica in sync with app.js) ─────────────
{
  const fs = require('fs');
  const path = require('path');
  let src = '';
  try { src = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8'); } catch (e) { src = ''; }

  check("app.js handles the edit_result frame", src.includes("case 'edit_result':"));
  check('app.js edit_result surfaces a failure via showInSystemToastBar',
    /case 'edit_result':[\s\S]*?if \(data\.applied === false\)[\s\S]*?showInSystemToastBar/.test(src));
}

console.log(failures === 0 ? '\nALL PASS' : `\n${failures} FAILURE(S)`);
process.exit(failures === 0 ? 0 : 1);
