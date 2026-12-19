// Every colour the Dashboard paints has a name for what it is for and a value per scheme, written
// once in src/theme.css; nothing else in src writes a colour.
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join, relative } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const SRC = fileURLToPath(new URL('../src/', import.meta.url));
const THEME = 'theme.css';

/** Colours that stay as written, with why. */
const EXCEPTIONS = {
  // An agent definition names its colour (purple, blue, ...): the swatch shows that colour itself.
  'pages/AgentsPage.tsx': [
    'bg-purple-500', 'bg-blue-500', 'bg-green-500', 'bg-yellow-500', 'bg-red-500',
    'bg-orange-500', 'bg-pink-500', 'bg-cyan-500', 'bg-gray-500',
  ],
  // The fade at the foot of the rail is a mask: only its alpha counts, never its colour.
  'components/desk/desk.css': ['#000', '#000'],
};

const HUES = 'slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose';
const UTILITY = 'bg|text|border(?:-[xytrblse])?|ring(?:-offset)?|outline|fill|stroke|from|via|to|divide|decoration|accent|caret|placeholder|shadow|inset-shadow|inset-ring';
const NAMED = [
  'aliceblue', 'antiquewhite', 'aqua', 'aquamarine', 'azure', 'beige', 'bisque', 'black', 'blanchedalmond', 'blue',
  'blueviolet', 'brown', 'burlywood', 'cadetblue', 'chartreuse', 'chocolate', 'coral', 'cornflowerblue', 'cornsilk',
  'crimson', 'cyan', 'darkblue', 'darkcyan', 'darkgoldenrod', 'darkgray', 'darkgreen', 'darkgrey', 'darkkhaki',
  'darkmagenta', 'darkolivegreen', 'darkorange', 'darkorchid', 'darkred', 'darksalmon', 'darkseagreen',
  'darkslateblue', 'darkslategray', 'darkslategrey', 'darkturquoise', 'darkviolet', 'deeppink', 'deepskyblue',
  'dimgray', 'dimgrey', 'dodgerblue', 'firebrick', 'floralwhite', 'forestgreen', 'fuchsia', 'gainsboro',
  'ghostwhite', 'gold', 'goldenrod', 'gray', 'green', 'greenyellow', 'grey', 'honeydew', 'hotpink', 'indianred',
  'indigo', 'ivory', 'khaki', 'lavender', 'lavenderblush', 'lawngreen', 'lemonchiffon', 'lightblue', 'lightcoral',
  'lightcyan', 'lightgoldenrodyellow', 'lightgray', 'lightgreen', 'lightgrey', 'lightpink', 'lightsalmon',
  'lightseagreen', 'lightskyblue', 'lightslategray', 'lightslategrey', 'lightsteelblue', 'lightyellow', 'lime',
  'limegreen', 'linen', 'magenta', 'maroon', 'mediumaquamarine', 'mediumblue', 'mediumorchid', 'mediumpurple',
  'mediumseagreen', 'mediumslateblue', 'mediumspringgreen', 'mediumturquoise', 'mediumvioletred', 'midnightblue',
  'mintcream', 'mistyrose', 'moccasin', 'navajowhite', 'navy', 'oldlace', 'olive', 'olivedrab', 'orange',
  'orangered', 'orchid', 'palegoldenrod', 'palegreen', 'paleturquoise', 'palevioletred', 'papayawhip', 'peachpuff',
  'peru', 'pink', 'plum', 'powderblue', 'purple', 'rebeccapurple', 'red', 'rosybrown', 'royalblue', 'saddlebrown',
  'salmon', 'sandybrown', 'seagreen', 'seashell', 'sienna', 'silver', 'skyblue', 'slateblue', 'slategray',
  'slategrey', 'snow', 'springgreen', 'steelblue', 'tan', 'teal', 'thistle', 'tomato', 'turquoise', 'violet',
  'wheat', 'white', 'whitesmoke', 'yellow', 'yellowgreen',
].join('|');

const PATTERNS = {
  hex: /(?<![\w&])#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})(?![\w-])/gi,
  function: /\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(/g,
  palette: new RegExp(`(?<![\\w-])(?:${UTILITY})-(?:(?:${HUES})-\\d{2,3}|white|black)(?![\\w-])`, 'g'),
  // Tailwind's arbitrary values: text-[red].
  bracket: new RegExp(`-\\[(?:${NAMED})\\]`, 'gi'),
};
// Only a stylesheet can call color(); in code it is any function of that name.
const CSS_PATTERNS = {
  colorFunction: /\bcolor\(/g,
  named: new RegExp(`(?:^|[;{\\s])(?:color|background(?:-color)?|border(?:-[a-z]+)*|outline(?:-color)?|fill|stroke|box-shadow|text-shadow|caret-color|accent-color|text-decoration(?:-color)?|stop-color|flood-color|column-rule(?:-color)?)\\s*:[^;{}]*?\\b(?:${NAMED})\\b`, 'gi'),
};
const CODE_PATTERNS = {
  // Inline styles and SVG attributes: style={{ color: 'red' }}, fill="white".
  named: new RegExp(`\\b(?:color|background|backgroundColor|borderColor|outlineColor|fill|stroke|stopColor|floodColor)\\s*[:=]\\s*\\{?\\s*['"\`](?:${NAMED})\\b`, 'g'),
};

function sources(dir = SRC) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sources(path);
    return /\.(?:css|tsx?|m?js)$/.test(entry.name) ? [relative(SRC, path)] : [];
  });
}

/** The text that ends up in the page: comments say things about colours without painting any. */
function withoutComments(file, text) {
  if (file.endsWith('.css')) return text.replace(/\/\*[\s\S]*?\*\//g, (comment) => comment.replace(/[^\n]/g, ' '));
  const scanner = ts.createScanner(ts.ScriptTarget.Latest, false,
    file.endsWith('.tsx') ? ts.LanguageVariant.JSX : ts.LanguageVariant.Standard, text);
  let kept = '';
  for (let kind = scanner.scan(); kind !== ts.SyntaxKind.EndOfFileToken; kind = scanner.scan()) {
    const token = scanner.getTokenText();
    const comment = kind === ts.SyntaxKind.SingleLineCommentTrivia || kind === ts.SyntaxKind.MultiLineCommentTrivia;
    kept += comment ? token.replace(/[^\n]/g, ' ') : token;
  }
  return kept;
}

/** Every colour a file writes, as `line: text`. */
function coloursIn(file) {
  const text = withoutComments(file, readFileSync(join(SRC, file), 'utf8'));
  const patterns = { ...PATTERNS, ...(file.endsWith('.css') ? CSS_PATTERNS : CODE_PATTERNS) };
  return Object.values(patterns).flatMap((pattern) => [...text.matchAll(pattern)].map((match) => ({
    line: text.slice(0, match.index).split('\n').length,
    text: match[0].trim(),
  })));
}

const found = new Map(sources().filter((file) => file !== THEME).map((file) => [file, coloursIn(file)]));

test('no file under src writes a colour of its own', () => {
  const stray = [...found].flatMap(([file, colours]) => {
    const allowed = [...(EXCEPTIONS[file] ?? [])];
    return colours.filter(({ text }) => {
      const index = allowed.indexOf(text);
      if (index === -1) return true;
      allowed.splice(index, 1);
      return false;
    }).map(({ line, text }) => `${file}:${line}  ${text}`);
  });
  assert.deepEqual(stray, [], `Name these in src/${THEME} and use the name:\n${stray.join('\n')}`);
});

test('every exception on the list is still in its file', () => {
  for (const [file, allowed] of Object.entries(EXCEPTIONS)) {
    const texts = (found.get(file) ?? []).map(({ text }) => text);
    for (const colour of allowed) assert.ok(texts.includes(colour), `${file} no longer has ${colour}: drop it from the list`);
  }
});

const theme = readFileSync(join(SRC, THEME), 'utf8');

/** The body of the first rule of theme.css with this selector. */
function block(selector) {
  const start = theme.indexOf(`${selector} {`);
  assert.notEqual(start, -1, `${THEME} has no ${selector} block`);
  return theme.slice(start, theme.indexOf('\n}', start));
}

/** The custom properties a rule of theme.css declares. */
function declared(selector) {
  return [...block(selector).matchAll(/^\s*(--[\w-]+)\s*:/gm)].map((match) => match[1]).sort();
}

test('every colour has a value in both schemes', () => {
  const light = declared(':root');
  const dark = declared('[data-scheme="dark"]');
  assert.ok(light.length > 40, 'the light block was not found whole');
  assert.deepEqual(dark, light);
});

test('every colour name the code uses is defined', () => {
  const styles = sources().filter((file) => file.endsWith('.css')).map((file) => readFileSync(join(SRC, file), 'utf8')).join('\n');
  const defined = new Set([...styles.matchAll(/(--[\w-]+)\s*:/g)].map((match) => match[1]));
  // Set by Tailwind, the component library or a style={{ '--name': ... }} where they are used.
  const runtime = /^--(?:tw-|radix-|accordion-|side$|w$|glow$|bot$)/;
  const code = sources().map((file) => [file, withoutComments(file, readFileSync(join(SRC, file), 'utf8'))]);
  const missing = new Set();
  for (const [file, text] of code) {
    for (const [, name] of text.matchAll(/var\((--[\w-]+)/g)) {
      // `var(--heat-${shade})` names a family: some name must start with it.
      const known = name.endsWith('-') ? [...defined].some((each) => each.startsWith(name)) : defined.has(name);
      if (!known && !runtime.test(name)) missing.add(`${file}: ${name}`);
    }
    if (file.endsWith('.css')) continue;
    // Tailwind colour classes for the names theme.css gives: bg-success-soft needs --color-success-soft.
    const roots = [...theme.matchAll(/^\s*--color-([a-z]+)/gm)].map((match) => match[1]);
    const classes = new RegExp(`(?<![\\w-])(?:${UTILITY})-((?:${[...new Set(roots)].join('|')})(?:-[a-z0-9]+)*)(?:/\\d+)?(?![\\w-])`, 'g');
    for (const [, name] of text.matchAll(classes)) {
      if (!defined.has(`--color-${name}`)) missing.add(`${file}: ${name}`);
    }
  }
  assert.deepEqual([...missing], []);
});

test('work in progress is blue everywhere, and a task still to do is grey', () => {
  // Running is blue, one per scheme: the maintainer's ruling of 2026-12-19 (decision b603d742 on the task wall) after
  // the page's ink made a running card's edge hard to tell from the card's own outline. Its tint and outline follow it.
  for (const [selector, fill, ink] of [[':root', '#2563eb', '#1d4ed8'], ['[data-scheme="dark"]', '#60a5fa', '#93c5fd']]) {
    assert.match(block(selector), new RegExp(`^\\s*--info:\\s*${fill};`, 'm'), selector);
    assert.match(block(selector), new RegExp(`^\\s*--info-ink:\\s*${ink};`, 'm'), selector);
  }
  assert.match(theme, /^\s*--info-soft:\s*color-mix\(in oklab, var\(--info\) var\(--tint\), transparent\);/m);
  assert.match(theme, /^\s*--info-line:\s*color-mix\(in oklab, var\(--info\) var\(--tint-line\), transparent\);/m);
  // The overview's doing segment and the rail's bars, a running card's edge, the workflow dot and the lanes' fill.
  assert.match(readFileSync(join(SRC, 'components/desk/desk.css'), 'utf8'), /\.s-doing \{ background: var\(--info\); \}/);
  const pages = readFileSync(join(SRC, 'components/desk/pages.css'), 'utf8');
  assert.match(pages, /\.d-task\.doing \{ box-shadow: inset 3px 0 0 var\(--info\)/);
  assert.match(readFileSync(join(SRC, 'pages/WorkflowsPage.tsx'), 'utf8'), /'bg-info animate-pulse'/);
  assert.match(readFileSync(join(SRC, 'components/execution/LaneStateBadge.tsx'), 'utf8'), /running: \{[^}]*fill: 'bg-info'/);
  // The task status map every task view reads: waiting is quiet, only what needs a look is amber.
  const code = ts.transpileModule(readFileSync(join(SRC, 'components/tasks/TaskCard.tsx'), 'utf8'), { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText;
  const exports = {};
  new Function('require', 'exports', code)((name) => (name.startsWith('@/') ? {} : require(name)), exports);
  const labels = new Proxy({}, { get: (_, key) => String(key) });
  const tone = (status) => exports.statusConfig(status, { taskCard: labels }).className;
  assert.equal(tone('pending'), 'bg-muted text-muted-foreground');
  assert.equal(tone('running'), 'bg-info-soft text-info-ink');
  assert.ok(!/warning/.test(tone('pending')));
  // A card's warnings over the grey of its lines: amber for stale work and a stopped executor, rose for stuck work and a wait on the user.
  assert.match(pages, /^\.d-task \.m \.warn, \.d-task \.n\.warn \{ color: var\(--warning-ink\); \}$/m);
  assert.match(pages, /^\.d-task \.m \.bad, \.d-task \.n\.bad \{ color: var\(--destructive-ink\); \}$/m);
});
