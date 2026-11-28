/**
 * Regression tests for BUG_0436 — "WebUI new-session confirm/cancel still creates the session."
 *
 * Run in Node.js (no browser needed):  node web_ui/test_new_session_cancel.js
 *
 * Context (see plan_bug0436_new_session_cancel.md): the *explicit* Cancel controls (native
 * `confirm()` + `#new-session-cancel`) were already correctly gated — a cancelled confirm emits
 * zero create. The real defect is the modal name-input Enter handler, which dispatched
 * `stacks_new` with NO guard that the modal was open, AND the modal had no Esc-close /
 * backdrop-close — so a "cancel" via Esc or a backdrop click left the modal open+focused and the
 * next Enter silently created a session. The fix gates Enter-to-create on `isModalOpen()` and
 * adds Esc-close + backdrop-close so a cancel gesture actually closes the modal (no create).
 *
 * This harness replicates the FIXED resetBtn + modal handlers (app.js ~6667-6713) against a tiny
 * DOM mock (no jsdom) with a `send` spy, following the existing web_ui/test_*.js pattern.
 *
 *   1. swap OFF + confirm→false     -> 0 messages (cancel respected)
 *   2. swap OFF + confirm→true      -> exactly one reset (guards against over-correction)
 *   3. swap ON  + resetBtn click    -> 0 messages, modal opened
 *   4. modal Cancel click           -> 0 messages, modal hidden
 *   5. modal hidden + name Enter    -> 0 messages   ← BUG_0436 discriminator (RED pre-fix)
 *   6. modal open  + name Enter     -> exactly one stacks_new (Enter-to-create still works)
 *   7. modal open  + Escape         -> modal hidden, 0 messages (new Esc-close)
 *   8. modal open  + backdrop click -> modal hidden, 0 messages (new backdrop-close)
 *   9. modal open  + card/child click -> modal stays open (backdrop-close must not misfire)
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) {
    console.log('  PASS ' + name);
  } else {
    console.error('  FAIL ' + name);
    failures++;
  }
}

// ── DOM mock (mirrors repro_bug0436_cancel.js) ──────────────────────────────
const sent = [];
const send = (m) => sent.push(m);

const elements = {};
function makeEl(id) {
  const el = { id, style: { display: 'none' }, value: '', _handlers: {} };
  el.focus = () => {};
  el.addEventListener = (ev, fn) => { (el._handlers[ev] ||= []).push(fn); };
  el.dispatchEvent = (ev, event) => (el._handlers[ev] || []).forEach((fn) => fn.call(el, event));
  // .click() models a click on the element itself (its own target), matching how the Enter
  // handler invokes `$('#new-session-create').click()`.
  el.click = () => el.dispatchEvent('click', { target: el, preventDefault() {} });
  return el;
}
function $(sel) {
  const id = sel.replace(/^#/, '');
  if (!elements[id]) elements[id] = makeEl(id);
  return elements[id];
}

// document mock: only the global Escape keydown (Esc-close) listener is registered.
const docHandlers = {};
global.document = { addEventListener: (ev, fn) => { (docHandlers[ev] ||= []).push(fn); } };

// ── Collaborator stubs used by the reset/create branches ────────────────────
global.localStorage = { removeItem() {} };
const clearAgentMessages = () => {};
const invalidateAllPanelCaches = () => {};
let CONFIRM_RESULT = false;
const confirm = () => CONFIRM_RESULT;

const state = { stackSwapEnabled: false, closedTabs: new Set(), sessionBusy: false };
const resetBtn = $('resetBtn');

// ── Replicate the EXACT (fixed) handlers from app.js:6667-6713 ──────────────
const isModalOpen = () => ($('#new-session-modal')?.style.display === 'block');      // app.js:6686

resetBtn.addEventListener('click', () => {                                           // app.js:6667
  if (state.stackSwapEnabled) {
    const el = $('#new-session-modal');
    $('#new-session-name').value = '';
    el.style.display = 'block';
    $('#new-session-name').focus();
  } else if (confirm('Reset the entire conversation and start a new session?')) {
    state.closedTabs.clear();
    localStorage.removeItem('agent-cascade-closed-tabs');
    clearAgentMessages();
    invalidateAllPanelCaches();
    send({ type: 'reset' });
  }
});
$('#new-session-cancel')?.addEventListener('click', () => {                          // app.js:6687
  $('#new-session-modal').style.display = 'none';
});
$('#new-session-create')?.addEventListener('click', () => {                           // app.js:6690
  const name = ($('#new-session-name').value || '').trim();
  $('#new-session-modal').style.display = 'none';
  state.closedTabs.clear();
  localStorage.removeItem('agent-cascade-closed-tabs');
  clearAgentMessages();
  invalidateAllPanelCaches();
  state.sessionBusy = true;
  send({ type: 'stacks_new', name });
});
$('#new-session-name')?.addEventListener('keydown', (e) => {                         // app.js:6701
  if (e.key === 'Enter') {
    e.preventDefault();
    if (isModalOpen()) $('#new-session-create')?.click();
  }
});
document.addEventListener('keydown', (e) => {                                        // app.js:6708
  if (e.key === 'Escape' && isModalOpen()) $('#new-session-modal').style.display = 'none';
});
$('#new-session-modal')?.addEventListener('click', (e) => {                          // app.js:6711
  if (e.target === $('#new-session-modal')) $('#new-session-modal').style.display = 'none';
});

// ── Case helpers ────────────────────────────────────────────────────────────
const resetCase = () => { sent.length = 0; };
const openModal = () => { state.stackSwapEnabled = true; $('new-session-modal').style.display = 'block'; };
const closeModal = () => { $('new-session-modal').style.display = 'none'; };
const pressEnter = () => $('new-session-name').dispatchEvent('keydown', { key: 'Enter', preventDefault() {} });
const pressEscape = () => (docHandlers.keydown || []).forEach((fn) => fn({ key: 'Escape', preventDefault() {} }));

// ── 1. swap OFF + confirm→false -> 0 messages ───────────────────────────────
{
  state.stackSwapEnabled = false; CONFIRM_RESULT = false; resetCase(); closeModal();
  resetBtn.click();
  check('1. swap OFF + confirm→false emits no message', sent.length === 0);
}

// ── 2. swap OFF + confirm→true -> exactly one reset ─────────────────────────
{
  state.stackSwapEnabled = false; CONFIRM_RESULT = true; resetCase(); closeModal();
  resetBtn.click();
  check('2. swap OFF + confirm→true sends exactly one reset',
    sent.length === 1 && sent[0].type === 'reset');
}

// ── 3. swap ON + resetBtn click -> 0 messages, modal opened ─────────────────
{
  state.stackSwapEnabled = true; resetCase(); closeModal();
  resetBtn.click();
  check('3. swap ON + resetBtn click opens modal with no message',
    sent.length === 0 && $('new-session-modal').style.display === 'block');
}

// ── 4. modal Cancel click -> 0 messages, modal hidden ───────────────────────
{
  resetCase();
  $('new-session-cancel').click();
  check('4. modal Cancel click hides modal with no message',
    sent.length === 0 && $('new-session-modal').style.display === 'none');
}

// ── 5. BUG_0436 DISCRIMINATOR: modal hidden + name Enter -> 0 messages ──────
{
  resetCase(); closeModal();
  pressEnter();
  check('5. modal hidden + name Enter emits no message (BUG_0436 guard)', sent.length === 0);
}

// ── 6. modal open + name Enter -> exactly one stacks_new ────────────────────
{
  resetCase(); openModal();
  pressEnter();
  check('6. modal open + name Enter sends exactly one stacks_new',
    sent.length === 1 && sent[0].type === 'stacks_new');
}

// ── 7. modal open + Escape -> modal hidden, 0 messages ──────────────────────
{
  resetCase(); openModal();
  pressEscape();
  check('7. modal open + Escape hides modal with no message',
    sent.length === 0 && $('new-session-modal').style.display === 'none');
}

// ── 8. modal open + backdrop click -> modal hidden, 0 messages ──────────────
{
  resetCase(); openModal();
  // Backdrop = a click whose target IS the modal element itself (bubbled).
  $('new-session-modal').dispatchEvent('click', { target: $('new-session-modal') });
  check('8. modal open + backdrop click hides modal with no message',
    sent.length === 0 && $('new-session-modal').style.display === 'none');
}

// ── 9. modal open + card/child click -> modal stays open ────────────────────
{
  resetCase(); openModal();
  const modalCard = makeEl('new-session-card');   // a distinct child element
  $('new-session-modal').dispatchEvent('click', { target: modalCard });
  check('9. modal open + card/child click leaves modal open',
    sent.length === 0 && $('new-session-modal').style.display === 'block');
}

console.log(failures === 0 ? '\nALL PASS (9 checks)' : `\n${failures} CHECK(S) FAILED`);
process.exit(failures === 0 ? 0 : 1);
