/**
 * BUG_0452 guard: the sessions panel Delete must dispatch stacks_delete WITHOUT
 * snapshot_id so the server routes to delete_stack (whole stack) instead of
 * delete_snapshot (one envelope). Run: node web_ui/test_session_panel_delete.js
 *
 * The panel collapses every snapshot of a stack_id into one card showing the newest,
 * so a per-snapshot delete only promotes the next-newest — "Delete does nothing".
 * app.js has exactly one stacks_delete dispatch (the panel's delete action), so this
 * pins that single payload directly against the live source: it fails against the
 * old code (which sent snapshot_id) and passes after the fix. open/swap still carry
 * a snapshot id, which this test leaves untouched.
 */
'use strict';

const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8');

let failures = 0;
function check(name, cond) {
  console.log((cond ? '  PASS ' : '  FAIL ') + name);
  if (!cond) failures++;
}

const dispatches = src.match(/type:\s*'stacks_delete'/g) || [];
check('exactly one stacks_delete dispatch in app.js', dispatches.length === 1);

// Anchor the send to the payload that BEGINS with type: 'stacks_delete' so the match
// cannot start at an earlier send() and swallow a snapshot_id from a sibling action.
const send = (src.match(/send\(\{\s*type:\s*'stacks_delete'[^]*?\}\)/) || [])[0] || '';
check('the delete dispatch carries stack_id', /stack_id:\s*stackId/.test(send));
check('the delete dispatch omits snapshot_id (BUG_0452)', send !== '' && !/snapshot_id/.test(send));

// open must still send the latest snapshot's id — we scoped the change to delete only.
check('open still sends target_snapshot_id: snapshotId', /target_snapshot_id:\s*snapshotId/.test(src));

process.exit(failures ? 1 : 0);
