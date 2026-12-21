/**
 * BUG_0659 Phase A — scheduled-jobs panel invariants.
 *
 * Run in Node.js (no browser):  node web_ui/test_bug0659_schedule_panel.js
 *
 * The scheduled-jobs backend ships FULL-REPLACEMENT semantics: POST /api/jobs/schedule
 * overwrites the stored schedule wholesale, and there is no GET-by-id route. Three
 * properties make the panel safe around that API and none of them were covered:
 *   1. Every save resends a copy of the fetched row spread with the edited fields, so
 *      fields the form does not render (skip_on_overlap) and engine history
 *      (last_fire_at, last_status) survive an edit. Dropping them is SILENT data loss.
 *   2. enable/disable is that same full-replacement POST with `enabled` flipped — there is
 *      no patch route, so an enable that sends only the flag would wipe the schedule.
 *   3. A never-fired schedule has NO last_fire_at / last_status keys at all (only the
 *      engine's mark_fire writes them), so the row renderers must tolerate undefined and
 *      must never print "undefined".
 *
 * The builders and formatters below are faithful mirrors of app.js. Like the sibling
 * test_bug0496_delete_index_alignment.js file, the source-text drift guard near the end
 * pins the real implementation, so a refactor fails HERE — not against a stale replica.
 */

'use strict';

let failures = 0;
function check(name, cond) {
  if (cond) { console.log('  PASS ' + name); }
  else { console.error('  FAIL ' + name); failures++; }
}

// ── Mirrors of the app.js constants ─────────────────────────────────────────────
const SCHEDULED_JOBS_TAB_NAME = 'scheduled-jobs';
const SCHEDULE_TYPES = ['interval', 'once', 'cron'];
const EFFORT_LABELS = { low: 'Low', medium: 'Med', high: 'High', ultra: 'Ultra' };
const EFFORT_LEVELS_UI = Object.keys(EFFORT_LABELS); // settings.EFFORT_LEVELS; no synthetic 'auto'
// Mirror of _schedAgentClasses: registered class names (verbatim, case-preserved). Tests
// reassign this per case to simulate the list loaded from GET /api/state.agents.
let AGENT_CLASSES_UI = ['generalist', 'orchestrator', 'coder', 'researcher'];
/** Faithful mirror of _schedDefaultAgentClass() — create-mode preselection. */
function defaultAgentClass() {
  if (AGENT_CLASSES_UI.indexOf('orchestrator') !== -1) return 'orchestrator';
  return AGENT_CLASSES_UI.length ? AGENT_CLASSES_UI[0] : '';
}

/**
 * Faithful mirror of the option list built by _schedPopulateAgentSelect(): the "(default)"
 * sentinel value '' first, then one option per class string verbatim, plus the edited row's
 * stored class re-added (at the front) when the live list no longer contains it.
 * Returns the option VALUES — a string array, never objects.
 */
function buildAgentOptionValues(editingKeep) {
  const names = AGENT_CLASSES_UI.slice();
  if (editingKeep && names.indexOf(editingKeep) === -1) names.unshift(editingKeep);
  return [''].concat(names);
}

/**
 * Faithful mirror of _schedBuildScheduleBody() — the full-replacement builder.
 */
function buildScheduleBody(jobId, base, fields) {
  const schedule = Object.assign({}, base || {}, fields);
  const typeFields = { interval: ['interval_seconds'], once: ['run_at'], cron: ['cron'] };
  for (const t in typeFields) {
    if (t !== schedule.type) typeFields[t].forEach((k) => { delete schedule[k]; });
  }
  if (schedule.effort == null || schedule.effort === '') delete schedule.effort;
  if (schedule.agent_class == null || schedule.agent_class === '') delete schedule.agent_class;
  if (schedule.payload == null || schedule.payload === '') delete schedule.payload;
  return { job_id: jobId, schedule: schedule };
}

/** Faithful mirror of _schedBuildToggleBody(). */
function buildToggleBody(jobId, base, enabled) {
  return buildScheduleBody(jobId, base, { enabled: !!enabled });
}

/** Faithful mirror of _schedValidateAndBuild() — presence/format checks only. */
function validateAndBuild(jobId, base, values) {
  if (!jobId) return { error: 'Enter a job_id first' };
  const type = values.type;
  if (SCHEDULE_TYPES.indexOf(type) === -1) return { error: 'Unknown schedule type: ' + type };

  const fields = { type: type, enabled: !!values.enabled };

  if (type === 'interval') {
    const n = Number(values.interval_seconds);
    if (!Number.isFinite(n) || n <= 0) return { error: 'interval_seconds must be a number greater than 0' };
    fields.interval_seconds = n;
  } else if (type === 'once') {
    const ms = Date.parse(values.run_at || '');
    if (!values.run_at || isNaN(ms)) return { error: 'run_at must be a valid local date/time' };
    fields.run_at = Math.floor(ms / 1000);
  } else { // cron
    const parts = String(values.cron || '').trim().split(/\s+/).filter(Boolean);
    if (parts.length !== 5) return { error: 'cron needs exactly 5 whitespace-separated fields (min hour dom mon dow)' };
    fields.cron = parts.join(' ');
  }

  if (values.effort) {
    if (EFFORT_LEVELS_UI.indexOf(values.effort) === -1) return { error: 'Unknown effort level: ' + values.effort };
    fields.effort = values.effort;
  } else {
    fields.effort = '';
  }

  if (values.agent_class) {
    const baseAgent = (base && base.agent_class) || '';
    if (values.agent_class !== baseAgent && AGENT_CLASSES_UI.indexOf(values.agent_class) === -1)
      return { error: 'Unknown agent class: ' + values.agent_class };
    fields.agent_class = values.agent_class;
  } else {
    fields.agent_class = '';
  }

  const payloadRaw = String(values.payload || '').trim();
  if (payloadRaw) {
    try {
      fields.payload = JSON.parse(payloadRaw);
    } catch (e) {
      fields.payload = payloadRaw;
    }
  } else {
    fields.payload = '';
  }

  return buildScheduleBody(jobId, base, fields);
}

/**
 * Faithful mirror of saveScheduledJob()'s two-step job-ensure branch: a free-text job_id not
 * in the enabled id list must be created (POST /api/jobs) BEFORE the schedule POST, and a failed
 * create must abort without posting the schedule. `fetchImpl` is a SYNCHRONOUS stub so the call
 * order and abort behavior are asserted deterministically in the synchronous test script (this
 * CommonJS file reports/exits at EOF; async microtasks would race past it). The async version in
 * app.js differs only by `await`, which does not change branch order. Mirrors:
 *   `if (!editing && _schedJobIds.indexOf(jobId) === -1) { ... if (!jobRes.ok) return; }`.
 * Returns { calls:[{url,ok}], saved, aborted }.
 */
function saveTwoStep({ editing, jobId, knownIds, fetchImpl }) {
  const calls = [];
  try {
    if (!editing && knownIds.indexOf(jobId) === -1) {
      const jobRes = fetchImpl('/api/jobs', { body: JSON.stringify({ job_id: jobId, enabled: true }) });
      calls.push({ url: '/api/jobs', ok: jobRes.ok });
      if (!jobRes.ok) return { calls, saved: false, aborted: true };
    }
    const res = fetchImpl('/api/jobs/schedule', {});
    calls.push({ url: '/api/jobs/schedule', ok: res.ok });
    return { calls, saved: res.ok, aborted: false };
  } catch (e) {
    return { calls, saved: false, aborted: false, error: e.message };
  }
}

// Faithful mirrors of the display formatters.
function fmtEpoch(v) {
  if (v == null || v === '') return '—';
  const num = Number(v);
  const ms = Number.isFinite(num) ? num * 1000 : Date.parse(v);
  return Number.isFinite(ms) ? new Date(ms).toLocaleString() : '—';
}
/**
 * Faithful mirror of the _schedFillForm payload gate. Strings round-trip RAW (the save path
 * now accepts plain text, so stringifying would store the quoted form); non-string non-null
 * payloads are pretty-printed as JSON and re-parse to themselves; null/absent → ''.
 */
function fillPayloadValue(base) {
  return base.payload == null ? ''
    : (typeof base.payload === 'string' ? base.payload : JSON.stringify(base.payload, null, 2));
}
function fmtNextFire(sch) {
  if (!sch || !('next_fire_at' in sch) || sch.next_fire_at === undefined) return '—';
  if (sch.next_fire_at === null) return '— (exhausted/disabled)';
  return fmtEpoch(sch.next_fire_at);
}
function fmtLastFire(v) {
  return (v == null) ? 'never' : fmtEpoch(v);
}
function fmtLastStatus(v) {
  return (v == null || v === '') ? '—' : String(v);
}
function typeSummary(sch) {
  const t = (sch && sch.type) || '?';
  if (t === 'interval') return 'interval ' + (sch.interval_seconds != null ? sch.interval_seconds + 's' : '?');
  if (t === 'once') return 'once ' + fmtEpoch(sch.run_at);
  if (t === 'cron') return 'cron `' + (sch.cron || '?') + '`';
  return t;
}

/** Faithful mirror of _schedEpochToLocalInput(): epoch number OR ISO string → control value. */
function epochToLocalInput(v) {
  if (v == null || v === '') return '';
  const num = Number(v);
  const ms = Number.isFinite(num) ? num * 1000 : Date.parse(v);
  if (!Number.isFinite(ms)) return '';
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + 'T' + p(d.getHours()) + ':' + p(d.getMinutes());
}

const keys = (o) => Object.keys(o).sort().join(',');

// ── 1. Save-body construction, per schedule type ────────────────────────────────
{
  // Fresh create, interval, "(none)" effort and no payload → neither key present.
  const body = validateAndBuild('quick', null, {
    type: 'interval', enabled: true, interval_seconds: '3600',
    run_at: '', cron: '', effort: '', payload: '',
  });
  check('interval create sends {job_id, schedule}', keys(body) === 'job_id,schedule');
  check('interval create carries job_id', body.job_id === 'quick');
  check('interval create schedule shape', keys(body.schedule) === 'enabled,interval_seconds,type');
  check('interval_seconds coerced to number 3600', body.schedule.interval_seconds === 3600);
  check('interval create enabled true', body.schedule.enabled === true);

  // effort selected → present.
  const withEffort = validateAndBuild('quick', null, {
    type: 'interval', enabled: true, interval_seconds: '30',
    run_at: '', cron: '', effort: 'ultra', payload: '',
  });
  check('effort selected is sent', withEffort.schedule.effort === 'ultra');

  // payload selected → parsed object, not a string.
  const withPayload = validateAndBuild('quick', null, {
    type: 'interval', enabled: true, interval_seconds: '60',
    run_at: '', cron: '', effort: '', payload: '{"message":"ping"}',
  });
  check('payload parsed to an object', typeof withPayload.schedule.payload === 'object'
    && withPayload.schedule.payload.message === 'ping');

  // Disabled on create is honored (explicit false, not dropped).
  const disabled = validateAndBuild('quick', null, {
    type: 'interval', enabled: false, interval_seconds: '60',
    run_at: '', cron: '', effort: '', payload: '',
  });
  check('explicit enabled:false is sent', disabled.schedule.enabled === false);

  // Client-side rejects only for presence/format; the backend stays authoritative.
  for (const bad of ['0', '-5', 'abc', '']) {
    const r = validateAndBuild('quick', null, {
      type: 'interval', enabled: true, interval_seconds: bad,
      run_at: '', cron: '', effort: '', payload: '',
    });
    check(`interval_seconds "${bad}" rejected client-side`, !!r.error && !r.schedule);
  }
}

// ── 2. once → epoch seconds from a local datetime-local string ──────────────────
{
  const local = '2026-12-25T09:00';
  const r = validateAndBuild('nightly', null, {
    type: 'once', enabled: true, interval_seconds: '',
    run_at: local, cron: '', effort: '', payload: '',
  });
  check('once run_at is epoch seconds', typeof r.schedule.run_at === 'number'
    && r.schedule.run_at === Math.floor(Date.parse(local) / 1000));
  check('once body has no interval_seconds/cron', keys(r.schedule) === 'enabled,run_at,type');
  check('once with empty run_at rejected', !!validateAndBuild('nightly', null, {
    type: 'once', enabled: true, interval_seconds: '', run_at: '', cron: '', effort: '', payload: '',
  }).error);
}

// ── 3. cron — 5 whitespace-separated fields, no evaluation ──────────────────────
{
  const r = validateAndBuild('everyday', null, {
    type: 'cron', enabled: true, interval_seconds: '',
    run_at: '', cron: '  */15   *  *   *  *  ', effort: '', payload: '',
  });
  check('cron fields normalized to single spaces', r.schedule.cron === '*/15 * * * *');
  const four = validateAndBuild('everyday', null, {
    type: 'cron', enabled: true, interval_seconds: '',
    run_at: '', cron: '*/15 * * *', effort: '', payload: '',
  });
  check('4-field cron rejected client-side (needs exactly 5)', !!four.error && !four.schedule);
  const six = validateAndBuild('everyday', null, {
    type: 'cron', enabled: true, interval_seconds: '',
    run_at: '', cron: '*/15 * * * * 2026', effort: '', payload: '',
  });
  check('6-field cron rejected client-side', !!six.error && !six.schedule);
  // Deliberately NOT validated: field ranges / actual cron semantics stay backend-owned.
  const nonsense = validateAndBuild('everyday', null, {
    type: 'cron', enabled: true, interval_seconds: '',
    run_at: '', cron: '99 99 99 99 99', effort: '', payload: '',
  });
  check('out-of-range cron passes client checks (backend is authoritative)',
    !nonsense.error && nonsense.schedule.cron === '99 99 99 99 99');
}

// ── 4. Full-replacement carry-over (the #1 correctness requirement) ─────────────
{
  // A real stored row: engine history + a flag the form never renders.
  const stored = {
    type: 'interval',
    interval_seconds: 3600,
    enabled: true,
    effort: 'low',
    payload: { message: 'keep me' },
    skip_on_overlap: false,
    next_fire_at: 1780000000.5,
    last_fire_at: 1779996400.25,
    last_status: 'ok',
  };

  // User opens Edit (which prefills every rendered field from the stored row, per
  // _schedFillForm) and changes ONLY interval_seconds. Rendered fields therefore come back
  // through the form; un-rendered fields ride along from the base spread.
  const r = validateAndBuild('nightly', stored, {
    type: 'interval', enabled: true, interval_seconds: '7200',
    run_at: '', cron: '', effort: 'low', payload: JSON.stringify(stored.payload, null, 2),
  });

  check('edited body preserves skip_on_overlap (field the form never renders)', r.schedule.skip_on_overlap === false);
  check('edited body preserves engine history last_fire_at', r.schedule.last_fire_at === 1779996400.25);
  check('edited body preserves engine history last_status', r.schedule.last_status === 'ok');
  check('edited body preserves next_fire_at', r.schedule.next_fire_at === 1780000000.5);
  check('edited body preserves payload', JSON.stringify(r.schedule.payload) === JSON.stringify({ message: 'keep me' }));
  check('edited field actually changed', r.schedule.interval_seconds === 7200);

  // Choosing "(none)" effort drops the key so the job default applies (documented intent),
  // and clearing the payload textarea removes the payload key rather than sending ''.
  const cleared = validateAndBuild('nightly', stored, {
    type: 'interval', enabled: true, interval_seconds: '7200',
    run_at: '', cron: '', effort: '', payload: '',
  });
  check('"(none)" effort removes the key instead of sending empty',
    !('effort' in cleared.schedule));
  check('clearing the payload box removes the stored payload on edit',
    !('payload' in cleared.schedule));
  // ... and the same builder deletes an empty-string payload.
  const emptyPayload = buildScheduleBody('nightly', { type: 'interval', payload: 'x' }, { payload: '' });
  check('empty payload deletes the key', !('payload' in emptyPayload.schedule));

  // Switching type must not leave the previous type's field behind in the replacement.
  const switched = buildScheduleBody('nightly',
    { type: 'interval', interval_seconds: 3600, skip_on_overlap: true },
    { type: 'cron', cron: '0 4 * * *', enabled: true });
  check('type switch drops the old interval_seconds', !('interval_seconds' in switched.schedule));
  check('type switch keeps skip_on_overlap', switched.schedule.skip_on_overlap === true);

  // Create mode (base null) must not invent history keys.
  const fresh = buildScheduleBody('new', null, { type: 'once', run_at: 1780000000, enabled: true });
  check('create sends no fabricated history keys',
    !('last_fire_at' in fresh.schedule) && !('last_status' in fresh.schedule));

  // The base object is never mutated (it is also the enable/disable base for the same row).
  const frozen = JSON.stringify(stored);
  validateAndBuild('nightly', stored, {
    type: 'interval', enabled: false, interval_seconds: '7200',
    run_at: '', cron: '', effort: 'high', payload: '{"a":1}',
  });
  check('base schedule is not mutated by a save', JSON.stringify(stored) === frozen);
}

// ── 5. enable/disable = flip + resend the whole stored schedule ─────────────────
{
  const stored = {
    type: 'once', run_at: 1780000000, enabled: true,
    effort: 'medium', skip_on_overlap: true,
    last_fire_at: 1779990000, last_status: 'ok',
  };

  const off = buildToggleBody('nightly', stored, false);
  check('disable flips enabled to false', off.schedule.enabled === false);
  check('disable resends job_id', off.job_id === 'nightly');
  check('disable keeps run_at', off.schedule.run_at === 1780000000);
  check('disable keeps effort', off.schedule.effort === 'medium');
  check('disable keeps skip_on_overlap', off.schedule.skip_on_overlap === true);
  check('disable keeps engine history', off.schedule.last_fire_at === 1779990000
    && off.schedule.last_status === 'ok');
  check('disable body is the full schedule (no partial patch)',
    keys(off.schedule) === 'effort,enabled,last_fire_at,last_status,run_at,skip_on_overlap,type');

  const on = buildToggleBody('nightly', stored, true);
  check('enable flips enabled to true', on.schedule.enabled === true);
  check('enable body has same field set as disable',
    keys(on.schedule) === keys(off.schedule));
}

// ── 6. Fire-time display tolerates absent / null / undefined ────────────────────
{
  // A schedule created by the UI has never fired: the history keys are ABSENT.
  const justCreated = { type: 'interval', interval_seconds: 60, enabled: true, next_fire_at: 1780000000.5 };
  check('next fire renders a date', fmtNextFire(justCreated) !== '' && fmtNextFire(justCreated) !== '—');
  check('absent last_fire_at renders "never", not undefined', fmtLastFire(justCreated.last_fire_at) === 'never');
  check('absent last_status renders an em dash, not undefined', fmtLastStatus(justCreated.last_status) === '—');

  // Exhausted / disabled: the engine stores an explicit null.
  check('null next_fire_at explains it is exhausted/disabled',
    /exhausted/.test(fmtNextFire({ next_fire_at: null })));

  // Explicit undefined / null values must not leak the string "undefined" or "null".
  for (const [label, v] of [['undefined', undefined], ['null', null], ['empty string', '']]) {
    for (const [fnName, fn] of [['fmtEpoch', fmtEpoch], ['fmtLastFire', fmtLastFire], ['fmtLastStatus', fmtLastStatus]]) {
      const out = fn(v);
      check(`${fnName}(${label}) does not print undefined/null`, out !== 'undefined' && out !== 'null');
    }
  }
  for (const [label, sch] of [['missing key', {}], ['undefined arg', undefined], ['null arg', null]]) {
    const out = fmtNextFire(sch);
    check(`fmtNextFire(${label}) does not print undefined`, out !== 'undefined' && out !== 'null');
  }

  // Type summary never prints undefined either.
  for (const sch of [{}, { type: 'interval' }, { type: 'once' }, { type: 'cron' }, { type: 'weird' }]) {
    const s = typeSummary(sch);
    check(`typeSummary(${sch.type === undefined ? 'no type' : sch.type}) has no undefined`, !s.includes('undefined'));
  }
}

// ── 7. Prefill of the datetime-local control ────────────────────────────────────
{
  // Mirrors _schedEpochToLocalInput(): a backend epoch must come back as the same local
  // wall-clock time the control displays (parse → format → parse is loss-free).
  const epoch = Math.floor(Date.parse('2026-12-25T09:00') / 1000);
  const value = epochToLocalInput(epoch);
  const p = (n) => String(n).padStart(2, '0');
  const d = new Date(epoch * 1000);
  check('epoch formats to a datetime-local value',
    value === d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + 'T' + p(d.getHours()) + ':' + p(d.getMinutes()));
  check('epoch → control value → same epoch', Math.floor(Date.parse(value) / 1000) === epoch);

  // The UI writes epoch seconds, but the backend ACCEPTS an ISO string for once.run_at, so a
  // row created by REST/an agent must still prefill instead of showing an empty control.
  check('ISO-string run_at prefills to the same value as the epoch',
    epochToLocalInput('2026-12-25T09:00') === value);
  check('numeric-string epoch prefills too', epochToLocalInput(String(epoch)) === value);

  // Absent / unparseable must yield '' (never 'NaN-NaN-...' or 'undefined').
  for (const [label, v] of [['null', null], ['undefined', undefined], ['empty', ''], ['garbage', 'not-a-date']]) {
    const out = epochToLocalInput(v);
    check(`epochToLocalInput(${label}) returns empty string`, out === '');
  }
}

// ── 7b. Edit round trip: prefill → save must preserve ANY stored payload ─────────
// This is the seam where full-replacement data loss actually happens. On Edit every
// rendered field is prefilled from the stored row, then Save sends whatever the form now
// holds — so a value the prefill DROPS is a value the save deletes (the empty-string
// sentinel means an empty box means "delete", not "leave alone").
// Scalar payloads are not hypothetical: the payload box accepts arbitrary JSON and the
// backend renders a non-dict payload directly as the prompt, so `payload: "hello"` is a
// real, creatable configuration.
{
  const shapes = [
    ['object', { message: 'keep me' }],
    ['array', [1, 2, 3]],
    ['empty object', {}],
    ['empty array', []],
    ['string', 'hello'],
    ['number', 42],
    ['zero', 0],
    ['boolean true', true],
    ['boolean false', false],
  ];
  for (const [label, payload] of shapes) {
    const stored = { type: 'interval', interval_seconds: 60, enabled: true, payload: payload, skip_on_overlap: true };
    // The form value comes from the mirrored prefill gate, NOT hand-written.
    const r = validateAndBuild('nightly', stored, {
      type: 'interval', enabled: true, interval_seconds: '7200',
      run_at: '', cron: '', effort: '', payload: fillPayloadValue(stored),
    });
    const same = !!r && !r.error && ('payload' in r.schedule)
      && JSON.stringify(r.schedule.payload) === JSON.stringify(payload);
    check(`payload ${label} survives prefill → save`, same);
  }

  // A missing / null payload must stay absent (empty box = nothing to store).
  for (const [label, base] of [['absent', { type: 'interval', interval_seconds: 60 }], ['null', { type: 'interval', payload: null }]]) {
    const r = validateAndBuild('nightly', base, {
      type: 'interval', enabled: true, interval_seconds: '7200',
      run_at: '', cron: '', effort: '', payload: fillPayloadValue(base),
    });
    check(`payload ${label} stays absent`, !('payload' in r.schedule));
  }

  // Same rule for effort: an stored effort prefills and comes back unchanged.
  const withEffort = { type: 'interval', interval_seconds: 60, enabled: true, effort: 'high' };
  const re = validateAndBuild('nightly', withEffort, {
    type: 'interval', enabled: true, interval_seconds: '7200',
    run_at: '', cron: '', effort: withEffort.effort, payload: fillPayloadValue(withEffort),
  });
  check('stored effort survives prefill → save', re.schedule.effort === 'high');
}

// ── 7b2. payload plain-text acceptance (box previously rejected non-JSON) ───────────
// The backend renders a string payload verbatim via the default {payload} template, so a
// plain message like `say moo` is a legitimate payload — the UI must not require JSON.
{
  const V = (payload) => ({
    type: 'interval', enabled: true, interval_seconds: '60',
    run_at: '', cron: '', effort: '', payload,
  });

  // Plain text that is not valid JSON is stored as the raw trimmed string (no error).
  const plain = validateAndBuild('quick', null, V('say moo'));
  check('plain text payload has no error', !plain.error);
  check('plain text stored as raw string', plain.schedule.payload === 'say moo');
  check('plain text payload is a string, not an object', typeof plain.schedule.payload === 'string');

  // Surrounding whitespace is trimmed; internal text is preserved verbatim.
  const padded = validateAndBuild('quick', null, V('  say  moo  '));
  check('plain text trimmed at edges only', padded.schedule.payload === 'say  moo');

  // A valid JSON object still parses to an object (unchanged behavior).
  const obj = validateAndBuild('quick', null, V('{"message":"ping"}'));
  check('JSON object still parses to an object',
    typeof obj.schedule.payload === 'object' && obj.schedule.payload.message === 'ping');

  // A quoted JSON scalar parses to a string; a bare JSON scalar parses to a number.
  const quoted = validateAndBuild('quick', null, V('"42"'));
  check('quoted JSON scalar parses to string', quoted.schedule.payload === '42');
  const bare = validateAndBuild('quick', null, V('42'));
  check('bare JSON scalar parses to number', bare.schedule.payload === 42);

  // Whitespace-only box → the empty-delete sentinel omits the key entirely (unchanged).
  const empty = validateAndBuild('quick', null, V('   '));
  check('whitespace-only payload omitted by sentinel', !('payload' in empty.schedule));

  // Edit round-trip: a stored string payload prefills RAW (no quotes) and re-validates to
  // the exact same string (fillPayloadValue mirrors the production prefill gate).
  const stored = { type: 'interval', interval_seconds: 60, enabled: true, payload: 'say moo' };
  check('string payload prefills raw (not JSON.stringify)', fillPayloadValue(stored) === 'say moo');
  const rt = validateAndBuild('nightly', stored, {
    type: 'interval', enabled: true, interval_seconds: '7200',
    run_at: '', cron: '', effort: '', payload: fillPayloadValue(stored),
  });
  check('string payload edit round-trips identically', !rt.error && rt.schedule.payload === 'say moo');
}

// ── 7b. agent_class (soul selector): default, validation, edit round-trip ──────
{
  const V = (o) => Object.assign({ type: 'interval', interval_seconds: 60, enabled: true, effort: '', payload: '' }, o);
  const prev = AGENT_CLASSES_UI;

  AGENT_CLASSES_UI = ['generalist', 'orchestrator', 'coder'];
  check('create default is orchestrator when listed', defaultAgentClass() === 'orchestrator');
  AGENT_CLASSES_UI = ['generalist', 'coder'];
  check('create default falls to first class when orchestrator absent', defaultAgentClass() === 'generalist');
  AGENT_CLASSES_UI = [];
  check('create default is empty sentinel when no classes listed', defaultAgentClass() === '');

  AGENT_CLASSES_UI = ['generalist', 'orchestrator', 'coder'];
  let r = validateAndBuild('j1', null, V({ agent_class: 'coder' }));
  check('valid agent_class stored verbatim', r.schedule && r.schedule.agent_class === 'coder');
  r = validateAndBuild('j1', null, V({ agent_class: 'ghost' }));
  check('unknown agent_class rejected', !!r.error && /Unknown agent class/.test(r.error));
  r = validateAndBuild('j1', null, V({ agent_class: 'Coder' }));
  check('agent_class is case-sensitive', !!r.error && /Unknown agent class/.test(r.error));
  r = validateAndBuild('j1', null, V({ agent_class: '' }));
  check('empty agent_class omitted from body', r.schedule && !('agent_class' in r.schedule));

  // On edit the control is prefilled from base, so read-back re-supplies the stored value
  // (mirrors the existing effort prefill→save case); the builder then preserves it.
  r = validateAndBuild('j1', { type: 'interval', interval_seconds: 5, agent_class: 'coder' }, V({ interval_seconds: 10, agent_class: 'coder' }));
  check('edit round-trip preserves stored agent_class', r.schedule.agent_class === 'coder');
  r = validateAndBuild('j1', { type: 'interval', interval_seconds: 5, agent_class: 'coder' }, V({ agent_class: '' }));
  check('choosing (default) on edit deletes the stored agent_class', !('agent_class' in r.schedule));

  AGENT_CLASSES_UI = [];
  r = validateAndBuild('j1', { type: 'interval', interval_seconds: 5, agent_class: 'coder' }, V({ agent_class: 'coder' }));
  check('deleted-soul class preserved when live list failed to load', !!r.schedule && r.schedule.agent_class === 'coder');

  // Contract: options are plain STRINGS sourced from st.agent_classes (verbatim registry
  // keys), NOT st.agents metadata dicts — a mixed-case fixture proves keys are not the
  // display names and are never rendered as "[object Object]".
  AGENT_CLASSES_UI = ['Admin', 'orchestrator'];
  const opts = buildAgentOptionValues('');
  check('selector options are plain strings, sentinel first', opts.length === 3 && opts[0] === '' && opts[1] === 'Admin' && opts[2] === 'orchestrator');
  check('every selector option is a string (never [object Object])', opts.every((o) => typeof o === 'string'));
  check('default preselects orchestrator from mixed-case list', defaultAgentClass() === 'orchestrator');
  const optsKeep = buildAgentOptionValues('gone');
  check('edited row class re-added when absent from live list', optsKeep[1] === 'gone');

  AGENT_CLASSES_UI = prev;

  // Drift pins: the real app.js must actually render + wire the control.
  const _fs = require('fs'), _p = require('path');
  const _src = (() => { try { return _fs.readFileSync(_p.join(__dirname, 'app.js'), 'utf8'); } catch (e) { return ''; } })();
  check("app.js creates the #sched-agent select", _src.includes("agentSelect.id = 'sched-agent'"));
  check('app.js defines _schedPopulateAgentSelect()', _src.includes('function _schedPopulateAgentSelect()'));
  check('app.js defines _schedDefaultAgentClass()', _src.includes('function _schedDefaultAgentClass()'));
  check('builder deletes empty agent_class', _src.includes("if (schedule.agent_class == null || schedule.agent_class === '') delete schedule.agent_class;"));
  check("validator emits fields.agent_class = '' on empty", _src.includes("fields.agent_class = '';"));
  check('refresh fetches /api/state for the agent list', _src.includes("await fetch('/api/state')"));
  check('reads verbatim st.agent_classes strings (not st.agents dicts)',
    _src.includes('Array.isArray(st.agent_classes) ? st.agent_classes : []'));
  check("does NOT populate the class list from st.agents (display metadata)",
    !/_schedAgentClasses\s*=\s*Array\.isArray\(st\.agents\)/.test(_src));
  check('read form includes agent_class', _src.includes("agent_class: val('sched-agent', 'value') || ''"));
}

// ── 7c. free-text job_id: two-step ensure-before-schedule save ────────────────
// job_id is now free-text (input + <datalist>), so a brand-new name must be created via
// POST /api/jobs before POST /api/jobs/schedule (the schedule route 404s on an unknown job).
// A known enabled id skips the redundant create; a failed create must abort (no schedule POST).
{
  const known = ['quick', 'orchestrator'];
  // Unknown id → create first, then schedule (create precedes schedule in the call order).
  const mk = (jobOk, schedOk) => ({
    '/api/jobs': { ok: jobOk }, '/api/jobs/schedule': { ok: schedOk },
  });
  let callsMade = 0;
  const route = (table) => (url) => { callsMade++; return table[url]; };

  // Case A: unknown id, both succeed → /api/jobs BEFORE /api/jobs/schedule.
  callsMade = 0;
  const a = saveTwoStep({ editing: false, jobId: 'nightly', knownIds: known, fetchImpl: route(mk(true, true)) });
  check('unknown job_id triggers a job-ensure POST',
    a.calls.some((c) => c.url === '/api/jobs'));
  check('job-ensure POST precedes the schedule POST',
    a.calls[0].url === '/api/jobs' && a.calls[1].url === '/api/jobs/schedule');
  check('both steps ok → saved', a.saved === true && a.aborted === false);

  // Case B: known id → no create, straight to schedule.
  callsMade = 0;
  const b = saveTwoStep({ editing: false, jobId: 'quick', knownIds: known, fetchImpl: route(mk(true, true)) });
  check('known enabled job_id skips the redundant job-ensure POST',
    b.calls.length === 1 && b.calls[0].url === '/api/jobs/schedule');
  check('known id saves without a job POST', b.saved === true);

  // Case C: create fails → abort, schedule NEVER posted.
  const c = saveTwoStep({ editing: false, jobId: 'badname', knownIds: known, fetchImpl: route(mk(false, true)) });
  check('failed job-ensure aborts before the schedule POST',
    c.aborted === true && c.saved === false && !c.calls.some((x) => x.url === '/api/jobs/schedule'));
  check('abort path made exactly one call (the failed create)', c.calls.length === 1);

  // Case D: editing (id already exists) → never creates, even for an id absent from the list.
  const d = saveTwoStep({ editing: true, jobId: 'legacy', knownIds: known, fetchImpl: route(mk(true, true)) });
  check('edit mode never POSTs /api/jobs (id is the existing record key)',
    !d.calls.some((x) => x.url === '/api/jobs') && d.calls[0].url === '/api/jobs/schedule');

  // Counterfactual probe: re-introducing the removed "always create" would fire both POSTs for
  // the known id (Case B) — confirm the predicate is what suppresses it, not a stub accident.
  const always = saveTwoStep({ editing: false, jobId: 'quick', knownIds: [], fetchImpl: route(mk(true, true)) });
  check('an id absent from the known list DOES trigger the ensure (predicate sensitivity)',
    always.calls[0].url === '/api/jobs');
}

// ── 8. Wiring / drift guard (pins the real app.js + index.html) ─────────────────
{
  const fs = require('fs');
  const path = require('path');
  const read = (f) => {
    try { return fs.readFileSync(path.join(__dirname, f), 'utf8'); } catch (e) { return ''; }
  };
  const src = read('app.js');
  const html = read('index.html');

  // Function-body extractor (a function ends at the next top-level `function` / section).
  const bodyOf = (name) => {
    const s = src.indexOf('function ' + name + '(');
    if (s < 0) return '';
    const rest = src.slice(s);
    const m = rest.match(/\n}\n/);
    return m ? rest.slice(0, m.index + 1) : '';
  };

  // 8a. The constant exists with the exact tab name (tab id / panel id derive from it).
  check("app.js defines SCHEDULED_JOBS_TAB_NAME = 'scheduled-jobs'",
    src.includes("const SCHEDULED_JOBS_TAB_NAME = 'scheduled-jobs'"));

  // 8b. Settings-modal entry point exists in index.html and app.js listens for it.
  check('index.html exposes #open-scheduled-jobs-btn',
    html.includes('id="open-scheduled-jobs-btn"'));
  check("app.js wires $('#open-scheduled-jobs-btn')",
    src.includes("$('#open-scheduled-jobs-btn').addEventListener('click'"));
  check('open-button handler re-creates the tab if it was closed',
    /if \(\$\('#open-scheduled-jobs-btn'\)\)[\s\S]*?if \(!document\.getElementById\('panelSub-' \+ SCHEDULED_JOBS_TAB_NAME\)\) \{\s*\n\s*initScheduledJobsTab\(\);/
      .test(src));
  check('open-button handler switches to the tab',
    /if \(\$\('#open-scheduled-jobs-btn'\)\)[\s\S]*?switchMainTab\('sub-' \+ SCHEDULED_JOBS_TAB_NAME\);/.test(src));

  // 8c. Refresh-on-open hook in switchMainTab (mirrors the MCP hook).
  check('switchMainTab refreshes the panel when the tab opens',
    /if \(tabId === 'sub-' \+ SCHEDULED_JOBS_TAB_NAME\) \{\s*\n\s*refreshScheduledJobsPanel\(\);/.test(src));

  // 8d. FOUR static-tab lifecycle exclusions. The brief's "mirror MCP" would have missed
  //     getActiveAgentName() and cleanupStaleSubAgents() — MCP is unguarded in both.
  const gStart = src.indexOf('function getActiveAgentName()');
  const gBody = gStart < 0 ? '' : src.slice(gStart, src.indexOf('\n}', src.indexOf("return name;", gStart)));
  check('getActiveAgentName() skips the static tab (else its name becomes target_agent)',
    gBody.includes('if (name === SCHEDULED_JOBS_TAB_NAME) return getSessionPrimaryInstanceName();'));
  const cBody = bodyOf('cleanupStaleSubAgents');
  check('cleanupStaleSubAgents() excludes the static tab (else the panel is blanked on state update)',
    cBody.includes('_staticTabs') && cBody.includes('SCHEDULED_JOBS_TAB_NAME'));
  check('sub-agent DOM prune skips the static tab',
    src.includes('if (agentName === SCHEDULED_JOBS_TAB_NAME) return; // skip static UI tab'));

  // 8e. Drift guard on the full-replacement builder — the load-bearing function.
  const bBody = bodyOf('_schedBuildScheduleBody');
  check('_schedBuildScheduleBody() exists', bBody.length > 0);
  check('_schedBuildScheduleBody() spreads the stored base first (carry-over)',
    bBody.includes("Object.assign({}, base || {}, fields)"));
  check('_schedBuildScheduleBody() drops other types\u2019 fields on a type switch',
    bBody.includes("const typeFields = { interval: ['interval_seconds'], once: ['run_at'], cron: ['cron'] };"));
  check('_schedBuildScheduleBody() omits empty effort',
    bBody.includes("if (schedule.effort == null || schedule.effort === '') delete schedule.effort;"));
  check('_schedBuildScheduleBody() omits empty payload',
    bBody.includes("if (schedule.payload == null || schedule.payload === '') delete schedule.payload;"));

  // 8f. Enable/disable really is a flip-and-resend of the same builder.
  const tBody = bodyOf('_schedBuildToggleBody');
  check('_schedBuildToggleBody() delegates to the full-replacement builder',
    tBody.includes('return _schedBuildScheduleBody(jobId, base, { enabled: !!enabled });'));

  // 8g. Drift guard on the validator: coercion rules asserted above must match app.js.
  const vBody = bodyOf('_schedValidateAndBuild');
  check('_schedValidateAndBuild() exists', vBody.length > 0);
  check('validator coerces run_at to epoch SECONDS',
    vBody.includes('fields.run_at = Math.floor(ms / 1000);'));
  const fBody = bodyOf('_schedEpochToLocalInput');
  check('_schedEpochToLocalInput() tolerates an ISO-string run_at (backend accepts both)',
    fBody.includes('const ms = Number.isFinite(num) ? num * 1000 : Date.parse(v);'));
  // The round trip lives across two functions: the prefill gate decides what the box shows,
  // and an empty box means DELETE. Pin the gate inside _schedFillForm's own body so a future
  // "objects only" or "always JSON.stringify" tweak (which would quote plain-text payloads) fails.
  const fillFormBody = bodyOf('_schedFillForm');
  check('_schedFillForm() exists', fillFormBody.length > 0);
  check("_schedFillForm shows string payloads raw, JSON.stringify's the rest (no quoted wipe)",
    fillFormBody.includes("base.payload == null ? ''")
    && fillFormBody.includes("typeof base.payload === 'string' ? base.payload : JSON.stringify(base.payload, null, 2)"));
  check('_schedFmtEpoch resolves epoch numbers OR ISO strings',
    bodyOf('_schedFmtEpoch').includes('const ms = Number.isFinite(num) ? num * 1000 : Date.parse(v);'));
  check('validator enforces interval_seconds > 0',
    vBody.includes('if (!Number.isFinite(n) || n <= 0)'));
  check('validator enforces exactly 5 cron fields',
    vBody.includes('if (parts.length !== 5)'));
  check('validator parses payload JSON',
    vBody.includes('fields.payload = JSON.parse(payloadRaw);'));
  check('validator sends an explicit empty effort/payload so clearing them deletes the stored value',
    vBody.includes("fields.effort = '';") && vBody.includes("fields.payload = '';"));
  check('validator does not evaluate cron or compute fire times (UX guard only)',
    !/next_fire/.test(vBody) && !/cronMatch|parseExpression/.test(vBody));

  // 8h. The edit base is a deep copy of the cached row, never the cache object itself.
  check('Edit snapshots the fetched schedule with a deep copy',
    src.includes("_schedEditing = { jobId: jobId, schedule: JSON.parse(JSON.stringify(sch)) };"));
  check('Edit uses the fetched row (no GET-by-id was invented)',
    !/fetch\('\/api\/jobs\/schedule\/' \+ (?!encodeURIComponent\(jobId\))/.test(src));

  // 8i. Guard discipline: every mutating handler shares one guard and clears it BEFORE
  //     its post-action refresh (the MCP toggle pattern).
  for (const fn of ['saveScheduledJob', 'onSchedToggleEnabled', 'deleteScheduledJob', 'refreshScheduledJobsPanel']) {
    const fb = bodyOf(fn);
    check(`${fn}() honors the shared clobber guard`, fb.includes('if (_schedFetchInFlight) return;'));
  }
  const tog = bodyOf('onSchedToggleEnabled');
  const guardClear = tog.indexOf('_schedFetchInFlight = false;');
  const refresh = tog.indexOf('refreshScheduledJobsPanel();');
  check('toggle clears the guard BEFORE refreshing (otherwise the refresh is a no-op)',
    guardClear >= 0 && refresh > guardClear);
  check('toggle reverts the checkbox when the backend rejects the flip',
    /if \(!ok\) checkbox\.checked = !enabled;/.test(tog));
  check('toggle always re-syncs after a rejection',
    /refreshScheduledJobsPanel\(\);/.test(tog));
  check('toggle surfaces the backend message (data.message || data.error)',
    /msg = data\.message \|\| data\.error \|\| msg;/.test(tog));
  const sv = bodyOf('saveScheduledJob');
  check('save surfaces the backend 400/404 message verbatim',
    sv.includes("const msg = data.message || data.error || ('Save failed (' + res.status + ')');"));
  check('save leaves edit mode on success',
    sv.includes('_schedEditing = null;'));

  // 8j. Delete path: confirm dialog + encodeURIComponent path param.
  const del = bodyOf('deleteScheduledJob');
  check('delete asks for confirmation first', del.includes("if (!confirm('Delete the schedule for \""));
  check('delete URL-encodes the job_id path segment',
    del.includes("fetch('/api/jobs/schedule/' + encodeURIComponent(jobId), { method: 'DELETE' })"));
  check('delete shows the backend message on 404/500',
    del.includes("const msg = data.message || data.error || ('Delete failed (' + res.status + ')');"));

  // 8k. Job-id list source (feeds the <datalist> suggestions): populated from GET /api/jobs,
  //     disabled jobs filtered out, and a 501/failure degrades to an inline message instead of
  //     throwing. (The id control itself is now free-text — see 8k-bis.)
  const rBody = bodyOf('refreshScheduledJobsPanel');
  check('job-id list source is GET /api/jobs', rBody.includes("await fetch('/api/jobs')"));
  check('job-id list filters out disabled jobs (POST /schedule would 404 on them)',
    rBody.includes("_schedJobIds = Object.keys(jobs).filter((jid) => jobs[jid] && jobs[jid].enabled !== false);"));
  check('/api/jobs failure leaves the job-id list empty without throwing',
    /_schedJobIds = \[\];/.test(rBody) && /catch \(e\)/.test(rBody));

  // 8k-bis. job_id is free-text (input + <datalist>), not a <select>. These pin the markup,
  //        the repurposed populate, edit-mode readonly, and the two-step ensure ordering.
  check("job_id control is a free-text <input id='sched-job-select'> (not a select)",
    src.includes("jobInput.type = 'text'")
      && src.includes("jobInput.id = 'sched-job-select'")
      && !/const jobSelect = document\.createElement\('select'\)/.test(src));
  check('the input is linked to <datalist id=sched-job-datalist> for suggestions',
    src.includes("jobInput.setAttribute('list', 'sched-job-datalist')")
      && src.includes("document.createElement('datalist')")
      && src.includes("jobDatalist.id = 'sched-job-datalist'"));
  const pBody = bodyOf('_schedPopulateJobSelect');
  check('_schedPopulateJobSelect() fills the datalist (no longer a select)',
    pBody.includes("document.getElementById('sched-job-datalist')")
      && pBody.includes("list.innerHTML = ''")
      && !pBody.includes('opt.textContent')          // options carry only a value for a datalist
      && !pBody.includes('(no enabled jobs)'));      // free-text needs no "(none)" sentinel
  check('_schedPopulateJobSelect() locks the id readonly while editing (immutable key)',
    pBody.includes('input.value = keep || \'\'' ) && pBody.includes('input.readOnly = !!keep'));
  const ensureAt = sv.indexOf("fetch('/api/jobs',");
  const schedAt = sv.indexOf("fetch('/api/jobs/schedule',");
  const abortAt = sv.indexOf('if (!jobRes.ok)');
  check('save creates an unknown job via POST /api/jobs before the schedule POST',
    ensureAt > 0 && schedAt > ensureAt);
  check('ensure is gated to create mode + an id absent from the enabled list',
    sv.includes("if (!editing && _schedJobIds.indexOf(jobId) === -1)"));
  check('ensure POST carries the minimal {job_id, enabled: true} def',
    sv.includes('body: JSON.stringify({ job_id: jobId, enabled: true }),'));
  check('a failed ensure aborts (returns) BEFORE any schedule POST',
    abortAt > 0 && abortAt < schedAt && sv.slice(abortAt, schedAt).includes('return;'));

  // 8l. Scope invariant: the panel may only touch the three documented routes. It must
  //     never gain a scheduler-start control (ENABLE_JOB_SCHEDULER is boot-only).
  const allowed = ['/api/jobs', '/api/jobs/schedule', '/api/jobs/schedule/'];
  const jobRoutes = [...new Set([...src.matchAll(/fetch\('(\/api\/jobs[^']*)'/g)].map(m => m[1]))];
  check('only /api/jobs, /api/jobs/schedule and /api/jobs/schedule/{id} are called: '
    + JSON.stringify(jobRoutes), jobRoutes.every(r => allowed.includes(r)) && jobRoutes.length > 0);
  check('app.js never references a scheduler start/stop endpoint',
    !/\/api\/(jobs\/)?scheduler/.test(src));
  // ENABLE_JOB_SCHEDULER is a boot-only server setting: it may appear in this file only as
  // prose (comment or banner text), never as code that reads, writes or toggles it.
  const flagLines = src.split('\n').filter((l) => l.includes('ENABLE_JOB_SCHEDULER'));
  check('ENABLE_JOB_SCHEDULER appears only in comments/banner prose, never as code ('
    + flagLines.length + ' line(s))',
    flagLines.length > 0 && flagLines.every((l) => {
      const t = l.trim();
      return t.startsWith('//') || t.includes('<code>ENABLE_JOB_SCHEDULER=true</code>');
    }));
  check('no settings or state access to ENABLE_JOB_SCHEDULER',
    !/settings\.ENABLE_JOB_SCHEDULER|state\.ENABLE_JOB_SCHEDULER/.test(src));

  // 8m. The static banner reflects the jobs-imply-scheduler contract: saving an enabled
  // schedule runs the scheduler, the last enabled one going stops it, and the panel itself
  // exposes no start/stop control.
  check('banner states the jobs-imply-scheduler contract and no-start/stop-control guarantee',
    /banner\.innerHTML = 'Schedules are stored here[\s\S]*?Saving an enabled schedule keeps the scheduler running[\s\S]*?This panel has no start\/stop control of its own\./.test(src));

  // 8n. Renderers must not interpolate raw values that can be undefined (M2 regression).
  const renderBody = bodyOf('renderScheduledJobsList');
  check('row render uses the undefined-tolerant formatters',
    renderBody.includes("_schedFmtNextFire(sch)")
      && renderBody.includes("_schedFmtLastFire(sch.last_fire_at)")
      && renderBody.includes("_schedFmtLastStatus(sch.last_status)"));
  check('row render uses textContent (no innerHTML injection of job ids)',
    !/\.innerHTML\s*=/.test(renderBody.replace("container.innerHTML = '';", '')));
}

console.log(failures === 0 ? '\nALL PASS' : `\n${failures} FAILURE(S)`);
process.exit(failures === 0 ? 0 : 1);
