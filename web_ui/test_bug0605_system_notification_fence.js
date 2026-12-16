/**
 * BUG_0605 — render the <system-notification> fence as its own visual section.
 *
 * Run in Node.js (no browser):  node web_ui/test_bug0605_system_notification_fence.js
 *
 * The backend fences drained system notes as
 *     <system-notification>\n{block}\n</system-notification>
 * (_SYSTEM_NOTE_OPEN/_SYSTEM_NOTE_CLOSE, compression/handler.py). The web UI delivers them
 * through TWO render paths, each handled differently:
 *   1. renderToolResult (dominant, FUNCTION role): raw text -> escapeHtml -> <pre><code>.
 *      It must SPLIT the fence out before escaping and emit each note as a
 *      <div class="system-notification"> section, escaping each segment separately.
 *   2. renderMarkdown (USER / SYSTEM-note paths): marked -> DOMPurify. It must REWRITE the
 *      fence to a whitelisted <section class="system-notification"> so it survives sanitization
 *      instead of being stripped to ordinary prose.
 *
 * Like test_bug0496 / test_bug0482, this replicates the relevant app.js logic and pins the
 * real source with a drift guard so a future refactor fails HERE, not against a stale replica.
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { console.error('  FAIL ' + name); failures++; }
}

// ── Mirror escapeHtml from app.js (see `function escapeHtml`) ─────────────────────
function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ── Mirror _SYS_NOTE_RE from app.js ───────────────────────────────────────────────
// Fence regex mirrors backend _SYSTEM_NOTE_OPEN/CLOSE (compression/handler.py:47-48).
const _SYS_NOTE_RE = /<system-notification>\n?([\s\S]*?)\n?<\/system-notification>/g;

/**
 * Faithful mirror of the renderToolResult plain-text branch: split RAW (un-escaped) fences
 * out BEFORE escaping, emit each note as a <div class="system-notification"> section, and
 * escape the surrounding body/tail segments separately. Empty segments are skipped so a
 * pure-note result emits no empty <pre> boxes.
 */
function renderToolResultPlainText(content) {
  let sysNoteHtml = '', sysLast = 0, snMatch;
  _SYS_NOTE_RE.lastIndex = 0;
  while ((snMatch = _SYS_NOTE_RE.exec(content))) {
    const body = content.slice(sysLast, snMatch.index);
    if (body.trim()) sysNoteHtml += `<pre class="tool-plain-text"><code>${escapeHtml(body)}</code></pre>`;
    sysNoteHtml += `<div class="system-notification"><span class="sys-note-label">System</span>${escapeHtml(snMatch[1].trim())}</div>`;
    sysLast = _SYS_NOTE_RE.lastIndex;
  }
  const tail = content.slice(sysLast);
  if (tail.trim()) sysNoteHtml += `<pre class="tool-plain-text"><code>${escapeHtml(tail)}</code></pre>`;
  return sysNoteHtml;
}

/**
 * Faithful mirror of the renderMarkdown top-of-function rewrite: fence -> whitelisted
 * <section class="system-notification"> so it survives DOMPurify (section/class are allowed).
 */
function renderMarkdownFenceRewrite(text) {
  return text.replace(_SYS_NOTE_RE, (_, inner) => `<section class="system-notification">${inner.trim()}</section>`);
}

// ── 1. Fenced plain text splits into body / note / body, note escaped ─────────────
{
  const input = 'command ran ok\n<system-notification>\nwarning one\n<script>alert(1)</script>\n</system-notification>\nrest of output';
  const out = renderToolResultPlainText(input);

  check('note emitted as a <div class="system-notification"> section',
    out.includes('<div class="system-notification">'));
  check('note carries the System label',
    out.includes('<span class="sys-note-label">System</span>'));
  check('note inner text is HTML-escaped (no live <script>)',
    !out.includes('<script>') && out.includes('&lt;script&gt;'));
  check('note inner text is trimmed of fence newlines',
    out.includes('warning one\n&lt;script&gt;alert(1)&lt;/script&gt;'));
  check('body before the fence survives in its own <pre>',
    /<pre class="tool-plain-text"><code>command ran ok\n<\/code><\/pre>/.test(out));
  check('body after the fence survives in its own <pre>',
    /<pre class="tool-plain-text"><code>\nrest of output<\/code><\/pre>/.test(out));
  // Structure: exactly two <pre> body blocks and one <div> note.
  check('exactly two body <pre> blocks around the single note',
    (out.match(/<pre class="tool-plain-text">/g) || []).length === 2 &&
    (out.match(/<div class="system-notification">/g) || []).length === 1);
  // Ordering: note sits between the two body blocks (not before/after both).
  check('note is emitted between the two body segments',
    out.indexOf('command ran ok') < out.indexOf('<div class="system-notification">') &&
    out.indexOf('<div class="system-notification">') < out.indexOf('rest of output'));
}

// ── 2. No-fence input is unchanged (single escaped <pre>, identical to old behavior) ─
{
  const plain = 'just some machine output with [brackets] and <tags> untouched';
  const out = renderToolResultPlainText(plain);
  const expected = `<pre class="tool-plain-text"><code>${escapeHtml(plain)}</code></pre>`;
  check('no-fence input renders exactly one escaped <pre> (unchanged semantics)',
    out === expected);
  check('no-fence input emits no system-notification div',
    !out.includes('system-notification'));
  check('no-fence special chars still escaped once',
    out.includes('&lt;tags&gt;') && !out.includes('&&lt;'));  // no double-escape of '&'
}

// ── 3. Pure-note result (no surrounding body) emits one section, no empty <pre> ──────
{
  const only = '<system-notification>\nsafe-mode truncation notice\n</system-notification>';
  const out = renderToolResultPlainText(only);
  check('pure-note result emits exactly one section',
    (out.match(/<div class="system-notification">/g) || []).length === 1);
  check('pure-note result emits no empty <pre> box',
    !out.includes('<pre'));
  check('pure-note inner is escaped and trimmed',
    out.includes('>safe-mode truncation notice<'));
}

// ── 4. Multiple fences -> multiple sections ────────────────────────────────────────
{
  const multi = 'A<system-notification>\nnote 1\n</system-notification>B<system-notification>\nnote 2\n</system-notification>C';
  const out = renderToolResultPlainText(multi);
  check('two fences produce two sections',
    (out.match(/<div class="system-notification">/g) || []).length === 2);
  check('both note bodies present and escaped',
    out.includes('note 1') && out.includes('note 2'));
}

// ── 5. renderMarkdown rewrite emits a whitelisted <section> container ──────────────
{
  const note = 'prefix\n<system-notification>\ndrained warning body\n</system-notification>\nsuffix';
  const out = renderMarkdownFenceRewrite(note);
  check('rewrite emits <section class="system-notification">',
    out.includes('<section class="system-notification">drained warning body</section>'));
  check('rewrite leaves the surrounding prose intact',
    out.startsWith('prefix') && out.endsWith('suffix'));
  check('rewrite removes the raw fence tags (no <system-notification> left)',
    !out.includes('<system-notification>'));
}

// ── 6. Source-text drift guard (keep this replica in sync with app.js) ──────────────
{
  const fs = require('fs');
  const path = require('path');
  let src = '';
  try { src = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8'); } catch (e) { src = ''; }

  // The shared fence regex must exist exactly as mirrored above.
  check("app.js defines _SYS_NOTE_RE with the backend fence pattern",
    src.includes('const _SYS_NOTE_RE = /<system-notification>\\n?([\\s\\S]*?)\\n?<\\/system-notification>/g;'));

  // renderMarkdown must rewrite fences to the whitelisted <section> BEFORE marked/DOMPurify.
  check('app.js renderMarkdown rewrites fences via _SYS_NOTE_RE',
    /text = text\.replace\(_SYS_NOTE_RE, \(_, inner\) => `<section class="system-notification">\$\{inner\.trim\(\)\}<\/section>`\)/.test(src));

  // ...and it must run BEFORE marked.parse, otherwise the raw <system-notification> tag reaches
  // DOMPurify and is stripped to prose (the exact bug we are pinning). Scope to the function body.
  const rmStart = src.indexOf('function renderMarkdown');
  const rmEnd = src.indexOf('\nfunction ', rmStart + 1);
  const rmBody = rmStart >= 0 ? src.slice(rmStart, rmEnd === -1 ? src.length : rmEnd) : '';
  check('renderMarkdown rewrites fences BEFORE marked.parse (ordering)',
    rmBody.indexOf('text.replace(_SYS_NOTE_RE') >= 0
      && rmBody.indexOf('marked.parse') > rmBody.indexOf('text.replace(_SYS_NOTE_RE)'));

  // renderToolResult plain-text branch must split RAW text (reset lastIndex, exec loop) and
  // emit the note as a <div>, escaping segments separately.
  const trStart = src.indexOf('function renderToolResult');
  const trEnd = src.indexOf('\nfunction ', trStart + 1);
  const toolBody = trStart >= 0 ? src.slice(trStart, trEnd === -1 ? src.length : trEnd) : '';
  check('renderToolResult resets _SYS_NOTE_RE.lastIndex before the exec loop',
    toolBody.includes('_SYS_NOTE_RE.lastIndex = 0'));
  check('renderToolResult loops with _SYS_NOTE_RE.exec(truncated)',
    /while \(\(snMatch = _SYS_NOTE_RE\.exec\(truncated\)\)\)/.test(toolBody));
  check('renderToolResult emits the note as a <div class="system-notification">',
    toolBody.includes('<div class="system-notification"><span class="sys-note-label">System</span>'));
  check('renderToolResult escapes each segment separately (no whole-string escapeHtml of truncated)',
    !/escapeHtml\(truncated\)/.test(toolBody) && /escapeHtml\(body\)/.test(toolBody) && /escapeHtml\(tail\)/.test(toolBody));
  // Media branch must remain untouched (still routes image results through renderMarkdown).
  check('renderToolResult media branch still uses tool-image-wrapper',
    toolBody.includes('class="tool-image-wrapper"'));

  // The <section> rewrite only survives because section+class are whitelisted. Pin that.
  check("DOMPurify ALLOWED_TAGS still whitelists 'section'",
    /ALLOWED_TAGS:[\s\S]*?'section'/.test(src));
  check("DOMPurify ALLOWED_ATTR still whitelists 'class'",
    /ALLOWED_ATTR:[\s\S]*?'class'/.test(src));
}

console.log(failures === 0 ? '\nALL PASS' : `\n${failures} FAILURE(S)`);
process.exit(failures === 0 ? 0 : 1);
