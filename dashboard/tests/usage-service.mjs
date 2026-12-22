// The usage routes of a service with usage to report, for the pages that read them: what is on its
// ledger is the test's to say, and every answer is checked against what the real routes are on record
// to answer (scripts/api_contract.json, kept in step with their response models by check_api_contract.py).
// Not a test file itself (npm test runs tests/*.test.mjs).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

export const CC = 'claude-code';
export const ALPHA = 'codex:alpha';
export const BETA = `${CC}:beta`;

// ---------------------------------------------------------------- the shape of an answer

const FACTS = new Map(Object.entries(JSON.parse(readFileSync(new URL('../../scripts/api_contract.json', import.meta.url), 'utf8')).routes)
  .filter(([fact]) => /^GET \/api\/(pricing\/)?usage[-/](overview|series) out /.test(fact)));
/** The fields an object always has, by the object. */
const REQUIRED = new Map();
for (const [fact, { required }] of FACTS) {
  const [, object, field] = /^(.*)\.(\w+)$/.exec(fact) ?? [];
  if (required && field) REQUIRED.set(object, [...REQUIRED.get(object) ?? [], field]);
}
const JS_TYPES = { string: 'string', integer: 'number', boolean: 'boolean', array: 'object', object: 'object' };

function matches(value, at) {
  const fact = FACTS.get(at);
  assert.ok(fact, `${at}: no such field`);
  if (value === null) { assert.ok(fact.nullable, `${at}: null`); return; }
  assert.equal(typeof value, JS_TYPES[fact.type], at);
  if (fact.enum) assert.ok(fact.enum.includes(value), `${at}: ${value}`);
  if (fact.pattern) assert.match(value, new RegExp(fact.pattern), at);
  if (fact.minimum !== undefined) assert.ok(value >= fact.minimum && value <= (fact.maximum ?? Infinity), `${at}: ${value}`);
  if (fact.type === 'array') value.forEach((item) => matches(item, `${at}[]`));
  else if (fact.type === 'object') {
    const anyKey = FACTS.has(`${at}.*`);
    for (const [name, item] of Object.entries(value)) matches(item, anyKey ? `${at}.*` : `${at}.${name}`);
    for (const field of REQUIRED.get(at) ?? []) assert.ok(field in value, `${at}.${field}: missing`);
  }
}

/** What a route answers, refused where the real one could not have said it. */
export function answered(route, data) {
  const body = { success: true, data, message: '' };
  matches(body, `GET ${route} out 200(application/json)`);
  return body;
}

// ---------------------------------------------------------------- amounts

export const value = (output, extra = {}) => ({ output_tokens: output, input_tokens: output * 100,
  cache_creation_tokens: 0, cache_read_tokens: output * 1000, requests: 3, ...extra });

/**
 * The amounts beside a series: the steps and groups are its own. `costs(start, key)` is what a
 * group's requests in a step come to, and how many of them have no amount.
 */
export function amountsOf(series, costs = () => ['1.000000000000'], changes = {}) {
  const left = new Map();
  const buckets = series.buckets.map(({ start, values }) => {
    const unpriced = {};
    const amounts = Object.fromEntries(Object.entries(values).map(([key, { requests }]) => {
      const [amount, missing = amount === null ? requests : 0] = costs(start, key);
      if (missing > 0) {
        unpriced[key] = missing;
        left.set(key, (left.get(key) ?? 0) + missing);
      }
      return [key, { amount_usd: amount, priced_requests: requests - missing, unpriced_requests: missing, assumed_tier_requests: 0 }];
    }));
    return { start, values: amounts, unpriced };
  });
  return {
    basis: 'api_equivalent', currency: 'USD', buckets,
    unpriced: [...left].sort(([, a], [, b]) => b - a).map(([key, requests]) => (
      { key, harness: key.split(':')[0], model: key.split(':')[1] || null, requests })),
    unpriced_hosts: [], pending_requests: 0, catalog_version: 'list-2', first_catalogs: [],
    ...changes,
  };
}

// ---------------------------------------------------------------- the clock of the service

export const TODAY = '2026-12-16';
const [HOUR, DAY] = [3_600_000, 86_400_000];
const ZONE = new Intl.DateTimeFormat('en', { timeZone: 'America/Los_Angeles', timeZoneName: 'longOffset' });
const two = (number) => String(number).padStart(2, '0');
export const shifted = (day, by) => new Date(Date.parse(`${day}T00:00:00Z`) + by * DAY).toISOString().slice(0, 10);
const daysFrom = (first, last) => Array.from({ length: (Date.parse(last) - Date.parse(first)) / DAY + 1 }, (_, index) => shifted(first, index));

const known = new Map();
/** Every hour there is in a day of the service: 23 where its clock goes forward, 25 where it goes back. */
function hoursOf(day) {
  if (!known.has(day)) {
    known.set(day, Array.from({ length: 48 }, (_, index) => {
      const at = Date.parse(`${day}T00:00:00Z`) + index * HOUR;
      const offset = ZONE.formatToParts(at).find(({ type }) => type === 'timeZoneName').value.slice('GMT'.length);
      return new Date(at + Number(offset.slice(0, 3)) * HOUR).toISOString().slice(0, 19) + offset;
    }).filter((start) => start.startsWith(day)));
  }
  return known.get(day);
}
/** The hour a clock of the service shows, the first of two. */
const hourAt = (day, hour) => hoursOf(day).find((start) => start.startsWith(`${day}T${two(hour)}`));

// ---------------------------------------------------------------- what is on its ledger

/** Dollars a message of each host costs. */
const PRICE = { [CC]: 2, codex: 5, 'new-host': 1 };
const NAMES = { 'p-ink': 'Ink', 'p-elm': 'Elm', 'p-oak': 'Oak' };
/** The colours of the charts; what has none is one group, `other`. */
const COLOURS = 7;

/** Its usage, a message one output token: {start, day, host, project, model, messages}. */
function ledgerOf({ now, today, uses }) {
  const fromToday = Object.entries(today).flatMap(([host, projects]) => (
    Object.entries(projects).map(([project, messages]) => [now.slice(0, 10), 2, host, project, messages])));
  return [...uses, ...fromToday].map(([day, hour, host, project, messages, model = host === CC ? BETA : `${host}:alpha`]) => (
    { start: hourAt(day, hour), day, host, project, model, messages }));
}

const GROUP_OF = { model: ({ model }) => model, project: ({ project }) => project, none: () => 'all' };
const identified = (split, key) => ({ key, color: null, members: [],
  label: split === 'model' ? key.split(':')[1] : NAMES[key] ?? null, harness: split === 'model' ? key.split(':')[0] : null });

/** The groups with a colour, by the place of it: the most used of the last year, whoever asks, the first used first. */
function coloured(ledger, split, since) {
  const groups = new Map();
  for (const use of ledger) {
    const key = GROUP_OF[split](use);
    if (use.day < since || key === 'unassigned' || key === 'all') continue;
    const { messages = 0, first = use.start } = groups.get(key) ?? {};
    groups.set(key, { messages: messages + use.messages, first: first < use.start ? first : use.start });
  }
  return [...groups].sort(([, a], [, b]) => b.messages - a.messages).slice(0, COLOURS)
    .sort(([, a], [, b]) => a.first.localeCompare(b.first)).map(([key]) => key);
}

/** What a step says of itself, whether its usage was `metered` or a session of it went without. */
function stateOf({ now, recordedFrom, unmetered }, grain, start, metered) {
  const day = start.slice(0, 10);
  // Of a session nobody metered an hour says no more than that it was at work, at nine in the morning.
  const missed = unmetered.includes(day) && (grain === 'day' || start === hourAt(day, 9));
  let state = 'measured';
  if (grain === 'hour' && Date.parse(start) > Date.parse(now) && !metered) state = 'upcoming';
  else if (recordedFrom === null || day < recordedFrom) state = 'no_record';
  else if (missed && grain === 'day') state = metered ? 'partial' : 'unmeasured';
  const incomplete = state === 'partial' || state === 'unmeasured';
  return { state, complete: state === 'measured', active: missed || metered, unmeasured: incomplete ? { [CC]: 1 } : {} };
}

/** The groups of a series out of the requests of each key, those that are `small` in one; the coloured first, then by key. */
function groupsOf(requests, split, palette, small) {
  const used = [...requests].sort(([, a], [, b]) => b - a);
  const members = used.filter(([key]) => small(key)).map(([key, count]) => {
    const { label, harness } = identified(split, key);
    return { key, label, harness, requests: count };
  });
  const groups = used.filter(([key]) => !small(key)).map(([key]) => ({ ...identified(split, key), color: palette.indexOf(key) + 1 || null }));
  if (members.length > 0) groups.push({ key: 'other', label: null, harness: null, color: null, members });
  const place = ({ color, key }) => `${color ?? COLOURS + 1}${key}`;
  return groups.sort((a, b) => place(a).localeCompare(place(b)));
}

/** The usage of these steps in one split and what it costs, as the service has it now. */
function seriesOf(service, { project, harness }, { grain, starts }, split, { fold = true } = {}) {
  const { now, today, uses, recordedFrom } = service;
  const everything = ledgerOf(service);
  const palette = coloured(everything, split, shifted(now.slice(0, 10), -364));
  const ledger = everything.filter((use) => (!harness || use.host === harness) && (!project || use.project === project));
  const small = (key) => fold && !palette.includes(key) && key !== 'unassigned' && key !== 'all';
  const requests = new Map();
  const dollars = new Map();
  const add = (counts, key, count) => counts.set(key, (counts.get(key) ?? 0) + count);
  const buckets = starts.map((start) => {
    const messages = new Map();
    for (const use of ledger.filter(({ day, start: hour }) => start === (grain === 'day' ? day : hour))) {
      const key = GROUP_OF[split](use);
      const shown = small(key) ? 'other' : key;
      add(requests, key, use.messages);
      add(messages, shown, use.messages);
      add(dollars, start + shown, use.messages * PRICE[use.host]);
    }
    const values = Object.fromEntries([...messages].map(([key, count]) => [key, value(count, { requests: count })]));
    return { start, ...stateOf(service, grain, start, messages.size > 0), values };
  });
  const since = { measured_from: recordedFrom, complete_from: recordedFrom, backfilled_until: null };
  const usage = {
    metric: 'usage_sum', grain, span: buckets.length, group_by: split, utc_offset_minutes: -480,
    groups: groupsOf(requests, split, palette, small), buckets,
    coverage: Object.fromEntries([...Object.keys(today), ...uses.map(([, , host]) => host)].map((host) => [host, since])),
    recorded_from: recordedFrom, last_used_at: ledger.map(({ start }) => start).sort().at(-1) ?? null, generated_at: `${TODAY}T13:10:00Z`,
  };
  return { usage, amounts: amountsOf(usage, (start, key) => [String(dollars.get(start + key))]) };
}

// ---------------------------------------------------------------- its routes

const DAYS = { '7d': 7, '30d': 30, '1y': 365 };

/** The days an overview is asked for, refused where the real routes refuse them (src/aiteam/api/series_query.py). */
function daysAsked({ range = '30d', first_day: first, last_day: last }, { now, recordedFrom }, refuse) {
  const today = now.slice(0, 10);
  if (first === undefined && last === undefined) {
    if (range === '24h') return { first: shifted(today, -1), last: today };
    return { first: range === 'all' ? recordedFrom ?? today : shifted(today, 1 - DAYS[range]), last: today };
  }
  if (!first || !last) refuse('first_day and last_day come in a pair');
  if (first > last || first < '2020-01-01' || last > today) refuse(`${first} to ${last}`);
  return { first, last };
}

/**
 * What a usage route answers now; `refuse(reason)` throws what the client does on a 400. Of the service:
 * `uses` are [day, hour, host, project, messages, model], `today` the usage of 02:00 today by host and
 * project, `recordedFrom` the day of its first record, `unmetered` the days a session went unmetered,
 * `now` the hour its clock is in.
 */
export function answerOf(service, path, refuse) {
  const { pathname, searchParams } = new URL(path, 'http://os');
  const { project_id: project, harness, ...ask } = Object.fromEntries(searchParams);
  const scope = { project, harness };
  const { now } = service;
  const today = now.slice(0, 10);
  const lastHours = () => [-2, -1, 0].flatMap((by) => hoursOf(shifted(today, by))).filter((start) => Date.parse(start) <= Date.parse(now)).slice(-24);
  const byDay = (first, last) => ({ grain: 'day', starts: daysFrom(first, last) });
  const answer = pathname.startsWith('/api/pricing/') ? 'amounts' : 'usage';
  const series = (steps, split, options) => seriesOf(service, scope, steps, split, options)[answer];

  if (pathname.endsWith('series')) {
    const steps = ask.grain === 'hour' ? { grain: 'hour', starts: lastHours() } : byDay(shifted(today, 1 - ask.span), today);
    assert.equal(steps.starts.length, Number(ask.span), 'as many steps as are asked for');
    return answered(pathname, series(steps, ask.group_by));
  }
  const { first, last } = daysAsked(ask, service, refuse);
  let range = byDay(first, last);
  if (ask.range === '24h') range = { grain: 'hour', starts: lastHours() };
  else if (first === last) range = { grain: 'hour', starts: hoursOf(first) };
  const both = (steps) => ({
    first_day: steps.starts[0].slice(0, 10), last_day: steps.starts.at(-1).slice(0, 10), model: series(steps, 'model'), project: series(steps, 'project'),
  });
  return answered(pathname, {
    year: both(byDay(shifted(today, -364), today)), range: { ...both(range), each_project: series(range, 'project', { fold: false }) },
  });
}
