// The one range of the usage page, as a visitor sets it and reads it (docs/usage-overview-design.md
// section 3.4). The numbered tests are the scenarios that were agreed on.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { all, textOf } from './page-harness.mjs';
import { openUsage } from './usage-page.mjs';
import { CC, shifted, TODAY } from './usage-service.mjs';

// ---------------------------------------------------------------- usage to report

/** Codex answered `messages` times for Ink on each of these days, at three in the afternoon: a message is five dollars. */
const daily = (days, messages = 1) => days.map((day) => [day, 15, 'codex', 'p-ink', messages]);
const ago = (days) => shifted(TODAY, -days);
const daysAgo = (from, to) => Array.from({ length: from - to + 1 }, (_, index) => ago(from - index));

/** One message a day for forty days; then today: ten for Ink through Codex, one for Elm through Claude, at two dollars. */
const FORTY = { uses: daily(daysAgo(39, 1)), recordedFrom: ago(39), today: { codex: { 'p-ink': 10 }, [CC]: { 'p-elm': 1 } } };
/** The same after three messages on a day long before the last year. */
const LONG = { ...FORTY, uses: [...daily([ago(500)], 3), ...FORTY.uses], recordedFrom: ago(500) };

// ---------------------------------------------------------------- what a visitor sees

const card = (page, title) => {
  const [found] = all(page.tree, (node) => node.type === 'section' && node.props['aria-label']?.startsWith(title));
  assert.ok(found, `a card named ${title}`);
  return found;
};
/** The trend, by whatever step it is drawn. */
const trendCard = (page) => all(page.tree, (node) => node.type === 'section' && Object.values(page.text.trendBy).includes(node.props['aria-label']))[0];
/** The five numbers as read, under the name of the range they are of. */
const tiles = (page) => {
  const [box] = all(page.tree, (node) => String(node.props.className).includes('d-sum'));
  return { range: textOf(all(box, (node) => node.type === 'p')[0]), figures: all(box, (node) => node.type === 'dd').map(textOf) };
};
const rowsOf = (page) => all(page.tree, (node) => node.props['data-project']).map((row) => (
  [row.props['data-project'], textOf(all(row, (node) => node.props['data-cell'] === 'figure')[0])]));
/** The columns of the trend: where each begins, and what pointing at it says. */
const columns = (page) => all(page.tree, (node) => node.props['data-step']).map((node) => node.props['data-step']);
const tipOf = (page, title) => {
  const found = page.tips.findLast((tip) => tip.title === title);
  assert.ok(found, `something to point at called ${title}`);
  return found;
};
const pressed = (page, group) => all(all(page.tree, (node) => node.props['aria-label'] === group)[0], (node) => node.props['aria-pressed'] === true).map(textOf);
const range = (page) => page.history.at(-1).get('range');
/** What the range bar says of the days besides its buttons. */
const barText = (page) => textOf(all(page.tree, (node) => node.props['aria-live'] === 'polite')[0]);

// ---------------------------------------------------------------- the heatmap under a hand

const mapOf = (page) => all(page.tree, (node) => node.type === 'svg' && node.props['aria-label']?.startsWith(page.text.heatmap))[0];
const cellsOf = (page) => new Map(all(mapOf(page), (node) => node.props['data-day']).map((node) => [node.props['data-day'], node.props]));
const faded = (page) => [...cellsOf(page).values()].filter(({ opacity }) => opacity < 1).map((cell) => cell['data-day']);
const lit = (page) => [...cellsOf(page).values()].filter(({ opacity }) => opacity === 1).map((cell) => cell['data-day']);
const selected = (page) => [...cellsOf(page).values()].filter((cell) => cell['aria-selected']).map((cell) => cell['data-day']);

/** What the browser hands the map with an event over a day, the map drawn at its own size. `focused` takes the days focused by it. */
function eventOver(page, day, { focused = [], ...extra } = {}) {
  const { x, y } = cellsOf(page).get(day);
  const width = Number(mapOf(page).props.viewBox.split(' ')[2]);
  const target = (name) => ({
    getAttribute: () => name, getBoundingClientRect: () => ({ left: 0, top: 0, width: 15, height: 15 }), focus: () => focused.push(name),
  });
  return {
    clientX: x + 7, clientY: y + 7, button: 0, pointerId: 1, pointerType: 'mouse', detail: 1, preventDefault() {}, target: target(day),
    currentTarget: {
      getBoundingClientRect: () => ({ left: 0, top: 0, width }), setPointerCapture() {},
      querySelector: (selector) => target(selector.match(/"(.*)"/)[1]),
    },
    ...extra,
  };
}
const send = (page, handler, day, extra) => page.act(() => mapOf(page).props[handler](eventOver(page, day, extra)));
const mouse = {
  down: (page, day) => send(page, 'onPointerDown', day),
  move: (page, day) => send(page, 'onPointerMove', day),
  /** Letting go is a click as well, to the browser. */
  up: async (page, day) => { await send(page, 'onPointerUp', day); await send(page, 'onClick', day); },
  press: async (page, day) => { await mouse.down(page, day); await mouse.up(page, day); },
  drag: async (page, ...days) => {
    await mouse.down(page, days[0]);
    for (const day of days.slice(1)) await mouse.move(page, day);
    await mouse.up(page, days.at(-1));
  },
};
const tooltip = (page) => all(page.tree, (node) => node.props.role === 'tooltip').map((node) => (
  [textOf(all(node, (part) => part.type === 'p')[0]), ...all(node, (part) => part.type === 'dt').map((term, index) => (
    `${textOf(term)} ${textOf(all(node, (part) => part.type === 'dd')[index])}`))]))[0];

/** Sets both dates of the form and sends it. */
async function pickDates(page, first, last) {
  const { text } = page;
  await page.press(text.customDates);
  for (const [label, day] of [[text.firstDay, first], [text.lastDay, last]]) {
    await page.act(() => dateField(page, label).onChange({ target: { value: day } }));
  }
  await page.act(() => all(page.tree, (node) => node.type === 'form')[0].props.onSubmit({ preventDefault() {} }));
}
const dateField = (page, label) => all(page.tree, (node) => node.type === 'input' && node.props['aria-label'] === label)[0].props;

// ---------------------------------------------------------------- the scenarios

test('1. the page opens on the last thirty days: the five numbers, the projects and the trend', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, ...FORTY });
    const { text } = page;
    assert.deepEqual(pressed(page, text.rangeLabel), [text.presets['30d']]);
    // 29 days of one message and today's ten at five dollars, one message at two.
    assert.deepEqual(tiles(page), { range: text.rangeNames['30d'], figures: ['≈ $197', '40', '40', text.days(30), text.days(40)] });
    assert.deepEqual(rowsOf(page), [['p-ink', '≈ $195'], ['p-elm', '≈ $2.00']]);
    assert.ok(textOf(card(page, text.projects)).includes(text.projectsSum(text.rangeNames['30d'], text.amountName, '≈ $197')));
    assert.equal(columns(page).length, 30);
    assert.ok(textOf(trendCard(page)).includes(text.trendMeta('≈ $6.57', '≈ $197')));
    assert.equal(barText(page), text.stretch('2026-11-17', TODAY));
  }
});

test('2. a preset changes the three together, and their numbers agree', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, ...LONG });
    const { text } = page;
    // Yesterday at three in the afternoon, then two this morning. The run of days in use is up to today in every range.
    const expected = {
      '24h': { sum: '≈ $57', messages: '12', active: text.hours(2), steps: 24, bar: '', name: text.rangeNames['24h'] },
      '7d': { sum: '≈ $82', messages: '17', active: text.days(7), steps: 7, bar: text.stretch('2026-12-10', TODAY), name: text.rangeNames['7d'] },
      '30d': { sum: '≈ $197', messages: '40', active: text.days(30), steps: 30, bar: text.stretch('2026-11-17', TODAY), name: text.rangeNames['30d'] },
      '1y': { sum: '≈ $247', messages: '50', active: text.days(40), steps: 53, bar: text.stretch('2025-12-17', TODAY), name: text.rangeNames['1y'] },
      all: { sum: '≈ $262', messages: '53', active: text.days(41), steps: 72, bar: text.stretch(ago(500), TODAY), name: text.allSince(ago(500)) },
    };
    for (const [preset, { sum, messages, active, steps, bar, name }] of Object.entries(expected)) {
      await page.press(text.rangeLabel, text.presets[preset]);
      assert.deepEqual(tiles(page), { range: name, figures: [sum, messages, messages, active, text.days(40)] }, preset);
      assert.ok(textOf(card(page, text.projects)).includes(text.projectsSum(name, text.amountName, sum)), preset);
      assert.ok(textOf(trendCard(page)).includes(sum), preset);
      assert.equal(columns(page).length, steps, preset);
      assert.equal(barText(page), bar, preset);
      assert.deepEqual(pressed(page, text.rangeLabel), [text.presets[preset]]);
      assert.equal(range(page), preset === '30d' ? null : preset);
    }
  }
});

test('3. two dates of one\'s own, only those there are records of', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, ...FORTY });
    const { text } = page;
    await page.press(text.customDates);
    for (const label of [text.firstDay, text.lastDay]) {
      const { type, min, max, required } = dateField(page, label);
      assert.deepEqual([type, min, max, required], ['date', ago(39), TODAY, true]);
    }
    await page.press(page.t.common.cancel);
    assert.equal(all(page.tree, (node) => node.type === 'form').length, 0);

    // The later one first is the same stretch.
    await pickDates(page, '2026-12-05', '2026-12-01');
    assert.equal(range(page), '2026-12-01..2026-12-05');
    assert.deepEqual(tiles(page), { range: text.stretch('2026-12-01', '2026-12-05'), figures: ['≈ $25', '5', '5', text.days(5), text.days(40)] });
    assert.deepEqual(rowsOf(page), [['p-ink', '≈ $25']]);
    assert.deepEqual(columns(page), ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05']);
    assert.ok(textOf(trendCard(page)).includes(text.trendMeta('≈ $5.00', '≈ $25')));
    assert.equal(barText(page), text.days(5));
    assert.deepEqual(pressed(page, text.rangeLabel), []);
  }
});

test('4. a day pressed on the heatmap is the range, by the hour; today is drawn whole', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, ...FORTY });
    const { text } = page;
    await mouse.press(page, TODAY);
    assert.equal(range(page), `${TODAY}..${TODAY}`);
    assert.deepEqual(tiles(page).figures, ['≈ $52', '11', '11', text.days(1), text.days(40)]);
    assert.ok(card(page, text.trendBy.hour));
    assert.equal(columns(page).length, 24);
    assert.deepEqual(tipOf(page, '12-16 02:00').rows[0], { label: text.amountName, value: '≈ $52.00' });
    assert.deepEqual(tipOf(page, '12-16 05:00').notes, [text.stepNothing, text.stepSoFar]);
    assert.deepEqual(tipOf(page, '12-16 06:00').notes, [text.stepAhead]);

    await mouse.press(page, '2026-12-01');
    assert.deepEqual(tiles(page).figures, ['≈ $5.00', '1', '1', text.days(1), text.days(40)]);
    assert.equal(columns(page).length, 24);
    assert.deepEqual(tipOf(page, '12-01 23:00').notes, [text.stepNothing]);
  }
  // Where the clocks went back there was one hour more.
  const page = await openUsage({ ...FORTY, uses: daily(['2026-11-01']), recordedFrom: '2026-11-01' });
  await mouse.press(page, '2026-11-01');
  assert.equal(columns(page).length, 25);
});

test('5. drawing across the heatmap takes every day from one to the other, told while it goes', async () => {
  for (const lang of ['zh', 'en']) for (const days of [['2026-12-01', '2026-12-08', '2026-12-10'], ['2026-12-10', '2026-12-08', '2026-12-01']]) {
    const page = await openUsage({ lang, ...FORTY });
    const { text } = page;
    const [from, midway, to] = days;
    await mouse.down(page, from);
    assert.equal(tooltip(page)[0], `${from} ${lang === 'zh' ? (from === '2026-12-01' ? '周二' : '周四') : (from === '2026-12-01' ? 'Tue' : 'Thu')}`);
    await mouse.move(page, midway);
    const count = from < to ? 8 : 3;
    const [first, last] = [from, midway].sort();
    assert.deepEqual(tooltip(page), [`${text.stretch(first, last)} · ${text.days(count)}`,
      `${text.amountName} ≈ $${count * 5}.00`, `${text.measureMessages} ${count}`, `${text.layerOutput} ${text.measureTokens} ${count}`]);
    assert.equal(lit(page).length, count);
    assert.equal(range(page), null, 'nothing is chosen until it is let go');
    await mouse.move(page, to);
    await mouse.up(page, to);
    assert.equal(tooltip(page), undefined);
    assert.equal(range(page), '2026-12-01..2026-12-10');
    // Ten days in a row, though they stand in two columns of the map.
    assert.deepEqual([selected(page)[0], selected(page).at(-1), selected(page).length], ['2026-12-01', '2026-12-10', 10]);
    assert.deepEqual(tiles(page).figures.slice(0, 2), ['≈ $50', '10']);
    assert.equal(columns(page).length, 10);
  }
});

test('5. a drag past what is on record keeps to it, and one that is broken off chooses nothing', async () => {
  const page = await openUsage(FORTY);
  await mouse.drag(page, '2026-11-10', '2026-10-01');
  assert.equal(range(page), `${ago(39)}..2026-11-10`);
  await mouse.down(page, '2026-12-01');
  await mouse.move(page, '2026-12-05');
  await send(page, 'onPointerCancel', '2026-12-05');
  await mouse.move(page, '2026-12-08');
  assert.equal(range(page), `${ago(39)}..2026-11-10`);
  // Days before the first record are nobody's to choose.
  await mouse.press(page, '2026-10-01');
  assert.equal(range(page), `${ago(39)}..2026-11-10`);
});

test('6. the cross, Escape and the same day once more go back to the preset before', async () => {
  const page = await openUsage(FORTY);
  const { text } = page;
  await page.press(text.rangeLabel, text.presets['7d']);
  const back = [() => page.press(text.clearDates), () => page.key('Escape'), () => mouse.press(page, '2026-12-01')];
  for (const clear of back) {
    await mouse.press(page, '2026-12-01');
    assert.equal(range(page), '2026-12-01..2026-12-01');
    await clear();
    assert.equal(range(page), '7d');
    assert.deepEqual(pressed(page, text.rangeLabel), [text.presets['7d']]);
    assert.equal(tiles(page).figures[0], '≈ $82');
  }
  // With a preset there is nothing to go back from.
  await page.key('Escape');
  assert.equal(range(page), '7d');
});

test('7. the heatmap keeps its year: the range stays bright and the rest fades, but for a year or all of it', async () => {
  const page = await openUsage(LONG);
  const { text } = page;
  const fadedUnder = { '24h': 363, '7d': 358, '30d': 335, '1y': 0, all: 0 };
  for (const [preset, count] of Object.entries(fadedUnder)) {
    await page.press(text.rangeLabel, text.presets[preset]);
    assert.equal(cellsOf(page).size, 365);
    assert.equal(faded(page).length, count, preset);
    assert.deepEqual(selected(page), [], 'a preset selects no day');
  }
  await mouse.drag(page, '2026-12-01', '2026-12-10');
  assert.deepEqual([lit(page)[0], lit(page).length, faded(page).length], ['2026-12-01', 10, 355]);
});

test('8. the run of days in use is the one up to today, whatever the range', async () => {
  // Three days up to today, after a gap; twelve days in a row in November.
  const page = await openUsage({ uses: daily([...daysAgo(39, 28), ...daysAgo(2, 1)]), recordedFrom: ago(39), today: { codex: { 'p-ink': 1 } } });
  const { text } = page;
  for (const preset of ['24h', '7d', '30d', '1y', 'all']) {
    await page.press(text.rangeLabel, text.presets[preset]);
    assert.equal(tiles(page).figures[4], text.days(3), preset);
  }
  await mouse.drag(page, ago(39), ago(30));
  assert.equal(tiles(page).figures[4], text.days(3));
  assert.ok(page.html.includes(text.streakNote(12)));
});

test('9. the trend goes by the hour, the day or the week, as its title says', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, uses: daily(daysAgo(99, 1)), recordedFrom: ago(99) });
    const { text } = page;
    const drawn = async (address) => {
      await page.go((history) => { history.push(new URLSearchParams(`range=${address}`)); });
      const [unit] = Object.entries(text.trendBy).filter(([, title]) => all(page.tree, (node) => node.type === 'section' && node.props['aria-label'] === title).length);
      return [unit[0], columns(page).length];
    };
    assert.deepEqual(await drawn('24h'), ['hour', 24]);
    assert.deepEqual(await drawn(`${ago(9)}..${ago(9)}`), ['hour', 24]);
    assert.deepEqual(await drawn(`${ago(9)}..${ago(8)}`), ['day', 2]);
    assert.deepEqual(await drawn(`${ago(61)}..${TODAY}`), ['day', 62]);
    // 63 days from a Thursday: a week is a column of the heatmap, Sunday first, so the ends are short.
    assert.deepEqual(await drawn(`${ago(62)}..${TODAY}`), ['week', 10]);
    assert.deepEqual(columns(page).slice(0, 3), ['2026-10-15', '2026-10-18', '2026-10-25']);
    assert.deepEqual(tipOf(page, text.stretch('2026-10-18', '2026-10-24')).rows[0].value, '≈ $35.00');
    assert.deepEqual(tipOf(page, text.stretch('2026-12-13', TODAY)).notes, [text.stepSoFar]);
    assert.deepEqual(await drawn('1y'), ['week', 53]);
  }
});

test('10. the address holds the range: reloaded, gone back to or opened elsewhere it is the same', async () => {
  const page = await openUsage(FORTY);
  const { text } = page;
  await mouse.drag(page, '2026-12-01', '2026-12-10');
  const seen = tiles(page);
  await page.reopen();
  assert.deepEqual(tiles(page), seen);
  const elsewhere = await openUsage({ ...FORTY, address: String(page.history.at(-1)) });
  assert.deepEqual(tiles(elsewhere), seen);
  await elsewhere.key('Escape');
  assert.equal(range(elsewhere), null, 'opened on picked days, it goes back to the usual range');

  // Not a range, none the service takes (days to come, or too long ago), or days before there was a record.
  for (const invalid of ['tomorrow', '2026-12-01', '2026-02-30..2026-03-02', '2026-12-10..2026-12-01', '8d', '..', '2026-12-01..',
    '2026-12-10..2026-12-17', '2019-01-01..2019-02-01', '2026-10-01..2026-10-05']) {
    const other = await openUsage({ ...FORTY, address: `range=${invalid}` });
    assert.deepEqual(pressed(other, text.rangeLabel), [text.presets['30d']], invalid);
    assert.equal(tiles(other).figures[0], '≈ $197', invalid);
    assert.equal(all(other.tree, (node) => node.props.role === 'alert').length, 0, invalid);
  }
  // Partly before the first record, as an old address may be: what of it there is.
  const clipped = await openUsage({ ...FORTY, address: `range=2026-10-01..${ago(38)}` });
  assert.equal(tiles(clipped).range, text.stretch(ago(39), ago(38)));
  assert.equal(barText(clipped), text.days(2));
  assert.deepEqual(columns(clipped), [ago(39), ago(38)]);
  const oneDay = await openUsage({ ...FORTY, address: `range=2026-10-01..${ago(39)}` });
  assert.equal(columns(oneDay).length, 24, 'the one day left goes by the hour, as any other');
});

test('11. the usage of a project, on its own page, goes by the same range', async () => {
  const project = { id: 'p-ink', name: 'Ink', root_path: '/ink', description: '', config: {}, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' };
  const page = await openUsage({ ...FORTY, entry: 'pages/ProjectDetailPage.tsx', exportName: 'ProjectDetailPage',
    params: { projectId: 'p-ink' }, address: 'tab=usage&harness=codex', others: { '/api/projects/p-ink': { data: project } } });
  const { text } = page;
  assert.deepEqual(tiles(page), { range: text.rangeNames['30d'], figures: ['≈ $195', '39', '39', text.days(30), text.days(40)] });
  await mouse.drag(page, '2026-12-01', '2026-12-10');
  assert.deepEqual(tiles(page).figures.slice(0, 2), ['≈ $50', '10']);
  assert.equal(faded(page).length, 355);
  assert.equal(page.history.at(-1).get('tab'), 'usage');
  // The whole page opens on what is seen here.
  const [link] = all(page.tree, (node) => node.type === 'a' && node.props.href.startsWith('/usage/overview'));
  assert.deepEqual(Object.fromEntries(new URLSearchParams(link.props.href.split('?')[1])),
    { project: 'p-ink', harness: 'codex', range: '2026-12-01..2026-12-10' });
  await page.press(text.clearDates);
  assert.equal(tiles(page).figures[0], '≈ $195');
});

test('12. a finger takes a day with a tap; its drag is the map\'s to scroll', async () => {
  const page = await openUsage(FORTY);
  const finger = { pointerType: 'touch' };
  await send(page, 'onPointerDown', '2026-12-01', finger);
  await send(page, 'onPointerMove', '2026-12-08', finger);
  assert.equal(tooltip(page), undefined);
  await send(page, 'onPointerCancel', '2026-12-08', finger);
  assert.equal(range(page), null);
  // Nothing keeps the browser from scrolling with it.
  assert.doesNotMatch(String(mapOf(page).props.className), /touch-/);

  await send(page, 'onPointerDown', '2026-12-01', finger);
  await send(page, 'onPointerUp', '2026-12-01', finger);
  await send(page, 'onClick', '2026-12-01', finger);
  assert.equal(range(page), '2026-12-01..2026-12-01');
  assert.equal(columns(page).length, 24);
});

test('13. the days are picked with the keyboard too, and read out as selected', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, ...FORTY });
    const { text } = page;
    assert.deepEqual([mapOf(page).props.role, mapOf(page).props['aria-multiselectable']], ['listbox', true]);
    const stops = () => [...cellsOf(page).values()].filter(({ tabIndex }) => tabIndex === 0).map((cell) => cell['data-day']);
    assert.deepEqual(stops(), [TODAY], 'one stop for the tab key');
    const key = async (name, day) => {
      const focused = [];
      await send(page, 'onKeyDown', day, { key: name, focused });
      if (focused.length) await send(page, 'onFocus', focused[0]);
      return focused;
    };
    assert.deepEqual(await key('ArrowLeft', TODAY), ['2026-12-09']);
    assert.deepEqual(await key('ArrowUp', '2026-12-09'), ['2026-12-08']);
    assert.deepEqual(stops(), ['2026-12-08']);
    assert.deepEqual(await key('Home', '2026-12-08'), [ago(39)]);
    assert.deepEqual(await key('ArrowUp', ago(39)), [], 'not past the first record');
    assert.deepEqual(await key('End', ago(39)), [TODAY]);
    assert.deepEqual(await key('ArrowDown', TODAY), []);

    await key(' ', '2026-12-08');
    assert.deepEqual(selected(page), ['2026-12-08']);
    assert.equal(cellsOf(page).get('2026-12-08')['aria-label'],
      `2026-12-08 ${lang === 'zh' ? '周二' : 'Tue'}, ${text.amountName} ≈ $5.00, ${text.measureMessages} 1, ${text.layerOutput} ${text.measureTokens} 1`);
    await key('Enter', '2026-12-08');
    assert.deepEqual(selected(page), []);
    const before = cellsOf(page).get('2026-10-01');
    assert.deepEqual([before['aria-disabled'], before.tabIndex], [true, undefined]);
  }
});

test('14. the range stays through another provider, measure and project', async () => {
  const page = await openUsage(FORTY);
  const { text } = page;
  await mouse.drag(page, '2026-12-10', TODAY);
  const days = `2026-12-10..${TODAY}`;
  await page.press(text.providerLabel, 'Claude');
  assert.equal(range(page), days);
  assert.deepEqual(tiles(page).figures.slice(0, 2), ['≈ $2.00', '1']);
  await page.press(text.providerLabel, text.allProviders);
  await page.press(text.measureLabel, text.measureMessages);
  assert.deepEqual(rowsOf(page), [['p-ink', '16'], ['p-elm', '1']]);
  await page.act(() => all(page.tree, (node) => node.props['data-project'] === 'p-elm')[0].props.onClick());
  assert.equal(range(page), days);
  assert.deepEqual(tiles(page).figures.slice(0, 2), ['≈ $2.00', '1']);
  await page.go((history) => { history.pop(); });
  assert.deepEqual(tiles(page).figures.slice(0, 2), ['≈ $82', '17']);
});

// ---------------------------------------------------------------- on the way there, and where there is nothing

const daysDrawn = (page) => all(page.tree, (node) => node.props['data-day']).length;
const waiting = (page) => all(page.tree, (node) => node.props['aria-busy'] === true).length === 1;
/** The messages of one day as its cell on the heatmap says. */
const messagesOf = (page, day) => parseInt(cellsOf(page).get(day)['aria-label'].split(`${page.text.measureMessages} `)[1], 10);
/** The messages of the range by each part of the page that adds them up, on a page that counts messages. */
const messagesIn = (page) => {
  const said = (section) => Number(/([\d,]+)$/.exec(textOf(all(section, (node) => node.type === 'section')[0]).match(/合计 [\d,]+/)[0])[1]);
  const total = (cells) => cells.reduce((sum, cell) => sum + Number(cell || 0), 0);
  const [table] = all(page.tree, (node) => node.type === 'table');
  return {
    tiles: Number(tiles(page).figures[1]), projects: said(card(page, page.text.projects)), trend: said(trendCard(page)),
    rows: total(rowsOf(page).map(([, figure]) => figure)),
    table: total(all(table, (node) => node.type === 'td').map(textOf).filter((cell) => /^\d+$/.test(cell))),
  };
};
const agreed = (messages) => ({ tiles: messages, projects: messages, trend: messages, rows: messages, table: messages });
/** A page that counts messages. */
const messagesPage = async (options) => {
  const page = await openUsage(options);
  await page.press(page.text.measureLabel, page.text.measureMessages);
  return page;
};

test('usage that comes in between two ranges is in every part of the page', async () => {
  // Given a page on the last 24 hours, and more usage since it was opened
  const page = await messagesPage({ today: { codex: { 'p-ink': 10 } }, address: 'range=24h&harness=codex' });
  const { text, service } = page;
  assert.deepEqual(messagesIn(page), agreed(10));
  service.today.codex['p-ink'] = 25;
  // When another range is chosen, then every part has it, the heatmap too
  await page.press(text.rangeLabel, text.presets['7d']);
  assert.deepEqual(messagesIn(page), agreed(25));
  assert.equal(messagesOf(page, TODAY), 25);
  // And the same where a day is pressed
  service.today.codex['p-ink'] = 40;
  await mouse.press(page, TODAY);
  assert.deepEqual(messagesIn(page), agreed(40));
  assert.equal(messagesOf(page, TODAY), 40);
});

test('while a range is on its way all the numbers before it stand together, and then change at once', async () => {
  const page = await messagesPage(LONG);
  const { text, service } = page;
  const seen = () => ({ tiles: tiles(page), rows: rowsOf(page), columns: columns(page), sums: messagesIn(page), today: messagesOf(page, TODAY) });
  const before = seen();
  service.today.codex['p-ink'] += 7;
  page.hold();
  await page.press(text.rangeLabel, text.presets.all);
  assert.deepEqual(seen(), before);
  assert.ok(waiting(page));
  // What was chosen is there to see already.
  assert.equal(faded(page).length, 0);
  assert.equal(barText(page), text.stretch(ago(500), TODAY));
  await page.answer();
  assert.ok(!waiting(page));
  assert.deepEqual([seen().sums, seen().today], [agreed(60), 18]);
  // Another provider's usage, or another project's, is another matter: what was there does not stand in for it.
  for (const choose of [() => page.press(text.providerLabel, 'Claude'), () => page.go((history) => { history.push(new URLSearchParams('project=p-elm')); })]) {
    page.hold();
    await choose();
    assert.equal(daysDrawn(page), 0);
    await page.answer();
    assert.equal(tiles(page).figures[1], '1');
  }
});

test('a range is one pair of requests; what the page has read it does not ask for again', async () => {
  const page = await openUsage(LONG);
  const { text } = page;
  const pair = (query) => ['/api/usage/overview', '/api/pricing/usage-overview'].map((path) => `${path}?${query}&project_id=`);
  page.asked();
  await page.press(text.rangeLabel, text.presets.all);
  assert.deepEqual(page.asked(), pair('range=all'));
  await mouse.press(page, '2026-12-01');
  assert.deepEqual(page.asked(), pair('first_day=2026-12-01&last_day=2026-12-01'));
  // Both ways to split it are in the answer.
  await page.press(text.splitLabel, text.byProject);
  assert.ok(all(page.tree, (node) => node.type === 'th').map(textOf).includes('Ink'));
  for (const preset of ['30d', 'all']) await page.press(text.rangeLabel, text.presets[preset]);
  await mouse.press(page, '2026-12-01');
  assert.deepEqual(page.asked(), []);
});

test('a page opened again shows nothing of the visit before, in any range', async () => {
  const page = await messagesPage({ today: { codex: { 'p-ink': 9 } } });
  const { text, service } = page;
  await mouse.press(page, TODAY);
  assert.deepEqual(messagesIn(page), agreed(9));
  await page.press(text.rangeLabel, text.presets['30d']);
  // Given usage that came while the page was closed
  service.today.codex['p-ink'] = 24;
  page.hold();
  await page.reopen();
  assert.equal(daysDrawn(page), 0, 'there are no numbers until they are read');
  await page.answer();
  await page.press(text.measureLabel, text.measureMessages);
  assert.deepEqual(messagesIn(page), agreed(24));
  // When a range is chosen that was looked at then
  await mouse.press(page, TODAY);
  assert.deepEqual(messagesIn(page), agreed(24));
});

test('a range looked at before a refresh is read again when it is gone back to', async () => {
  const page = await messagesPage({ today: { codex: { 'p-ink': 9 } }, address: 'range=24h' });
  const { text, service } = page;
  await page.press(text.rangeLabel, text.presets['7d']);
  service.today.codex['p-ink'] = 24;
  await page.press(text.refresh);
  assert.deepEqual(messagesIn(page), agreed(24));
  page.hold();
  await page.press(text.rangeLabel, text.presets['24h']);
  assert.ok(waiting(page), 'the numbers before the refresh do not pass for the range');
  assert.deepEqual(messagesIn(page), agreed(24));
  await page.answer();
  assert.ok(!waiting(page));
  assert.deepEqual([tiles(page).range, messagesIn(page)], [text.rangeNames['24h'], agreed(24)]);
});

test('today has the hours its clock will show: 23 where it goes forward, 25 where it goes back', async () => {
  for (const [day, offset, hours] of [['2026-03-08', '-08:00', ['00', '01', '03', '04']], ['2026-11-01', '-07:00', ['00', '01', '01', '02']]]) {
    const page = await openUsage({ today: {}, uses: [[day, 0, 'codex', 'p-ink', 1]], recordedFrom: day, now: `${day}T00:00:00${offset}` });
    const { text } = page;
    await mouse.press(page, day);
    assert.deepEqual(columns(page).slice(0, 4).map((start) => start.slice(11, 13)), hours);
    assert.equal(columns(page).length, day === '2026-03-08' ? 23 : 25);
    assert.deepEqual(tipOf(page, `${day.slice(5)} 00:00`).notes, [text.stepSoFar]);
    for (const hour of ['01', '03', '23']) assert.deepEqual(tipOf(page, `${day.slice(5)} ${hour}:00`).notes, [text.stepAhead]);
  }
});

test('the legend says what "other" holds over the year, whichever part of it is counted', async () => {
  // Nine models three days ago, two more than there are colours; today one of those two alone.
  const models = Array.from({ length: 9 }, (_, index) => [ago(3), 15, 'codex', 'p-ink', 20 - index, `codex:m-${index}`]);
  const page = await openUsage({ today: {}, uses: [...models, [TODAY, 1, 'codex', 'p-ink', 1, 'codex:m-8']], recordedFrom: ago(3) });
  const { text } = page;
  const held = () => page.hints.flatMap((hint) => hint.props?.figures ?? []).filter(({ label }) => /^m-\d$/.test(label)).map(({ label, value }) => [label, value]);
  const wholeYear = [['m-7', `13 ${text.measureMessages}`], ['m-8', `13 ${text.measureMessages}`]];
  for (const preset of ['1y', '7d', '24h']) {
    await page.press(text.rangeLabel, text.presets[preset]);
    assert.deepEqual(held(), wholeYear, preset);
  }
});

test('a range that does not come says so, and another can be chosen', async () => {
  const page = await openUsage(LONG);
  const { text } = page;
  page.service.failing = 1;
  await page.press(text.rangeLabel, text.presets.all);
  assert.ok(page.html.includes(page.t.common.loadFailed('service down')));
  assert.equal(daysDrawn(page), 0, 'nothing is shown as if it were this range');
  await page.press(text.rangeLabel, text.presets['7d']);
  assert.equal(tiles(page).figures[0], '≈ $82');
});

test('a mean is over the days there are records of', async () => {
  // Ten days on record, a message a day, today's among them: five dollars a day in every range.
  const page = await openUsage({ uses: daily(daysAgo(9, 1)), recordedFrom: ago(9), today: { codex: { 'p-ink': 1 } } });
  const { text } = page;
  for (const preset of ['30d', '1y', 'all']) {
    await page.press(text.rangeLabel, text.presets[preset]);
    assert.ok(textOf(trendCard(page)).includes(text.trendMeta('≈ $5.00', '≈ $50')), preset);
  }
});

test('a range without usage says so, and whether that is certain', async () => {
  for (const lang of ['zh', 'en']) {
    const page = await openUsage({ lang, uses: daily([ago(39), ago(20)]), recordedFrom: ago(39), today: {}, unmetered: [ago(15)] });
    const { text } = page;
    const said = () => textOf(trendCard(page));
    await page.press(text.rangeLabel, text.presets['7d']);
    assert.ok(said().includes(text.emptyRange) && said().includes(text.lastUsed('11-26 15:00')));
    assert.deepEqual(tiles(page).figures, ['$0', '0', '0', text.days(0), text.days(0)]);
    assert.ok(textOf(card(page, text.projects)).includes(text.emptyRange));
    assert.equal(all(page.tree, (node) => node.type === 'details').length, 0, 'and there is no table of it');
    // Today says the same, for all the hours that are still to come.
    await mouse.press(page, TODAY);
    assert.ok(said().includes(text.emptyRange) && said().includes(text.lastUsed('11-26 15:00')));
    assert.deepEqual(tiles(page).figures.slice(0, 4), ['$0', '0', '0', text.days(0)]);
    // On a range in the past the last use is beside the point.
    await mouse.drag(page, ago(38), ago(30));
    assert.ok(said().includes(text.emptyRange) && !said().includes(text.lastUsed('11-26 15:00')));
    // A session went unmetered on one of these days.
    await mouse.drag(page, ago(17), ago(12));
    assert.ok(said().includes(text.unmeteredRange) && said().includes(text.unmeteredHint));
    assert.deepEqual(tiles(page).figures.slice(0, 3), ['—', '—', '—']);
    assert.ok(textOf(card(page, text.projects)).includes(text.unmeteredRange));
    // By the hour that is not to be seen: the day of it is asked, and it is a day the session was at work.
    await mouse.press(page, ago(15));
    assert.ok(said().includes(text.unmeteredRange));
    assert.deepEqual(tiles(page).figures.slice(0, 4), ['—', '—', '—', text.days(1)]);
  }
});

test('before any usage is on record there is no day to pick, whatever sessions there were', async () => {
  for (const records of [{ recordedFrom: null }, { recordedFrom: ago(3), unmetered: [ago(3), ago(1)] }]) {
    const page = await openUsage({ today: {}, ...records });
    const { text } = page;
    assert.ok(all(page.tree, (node) => node.type === 'button' && textOf(node) === text.customDates)[0].props.disabled);
    assert.ok([...cellsOf(page).values()].every((cell) => cell['aria-disabled'] && cell.tabIndex === undefined));
    page.asked();
    await mouse.press(page, ago(1));
    assert.equal(range(page), null);
    assert.deepEqual(page.asked(), []);
    assert.ok(page.html.includes(text.emptyFresh));
    // Nor by an address from before the usage was taken away.
    const old = await openUsage({ today: {}, ...records, address: `range=${ago(3)}..${ago(1)}` });
    assert.deepEqual(pressed(old, text.rangeLabel), [text.presets['30d']]);
  }
});

test('the numbers of the trend are one table, a column for each group in it', async () => {
  const page = await openUsage(FORTY);
  const { text } = page;
  await mouse.drag(page, '2026-12-01', '2026-12-03');
  const [table, ...others] = all(page.tree, (node) => node.type === 'table');
  assert.equal(others.length, 0);
  assert.equal(textOf(all(table, (node) => node.type === 'caption')[0]), `${text.trendBy.day} · ${text.amountName}`);
  assert.deepEqual(all(table, (node) => node.type === 'th').map(textOf), [text.tableStep, 'alpha', '']);
  assert.deepEqual(all(table, (node) => node.type === 'td').map(textOf).slice(0, 2), ['2026-12-01 周二', '$5.00']);
});
