// Categories take the series colours of src/theme.css, in their fixed order: a tag is tinted by
// its slot and keeps the page's text; a bar or icon is drawn in it. The classes are written out
// whole so Tailwind finds them.

const TINTS = [
  'bg-series-1-soft', 'bg-series-2-soft', 'bg-series-3-soft', 'bg-series-4-soft',
  'bg-series-5-soft', 'bg-series-6-soft', 'bg-series-7-soft',
] as const;
export const SERIES_SLOTS = TINTS.length;

/** The tag of the category in `slot` (1 to 7; past 7 it wraps). */
export function categoryTag(slot: number): string {
  return `${TINTS[(slot - 1) % SERIES_SLOTS]} border-transparent text-foreground`;
}

/** The tag of a category outside the named ones. */
export const OTHER_TAG = 'bg-series-other-soft border-transparent text-foreground';

interface ToolColours {
  tag: string;
  bar: string;
}

// One slot per tool wherever it shows: a tag in the activity log, a bar in analytics.
const TOOLS: Record<string, ToolColours> = {
  Read: { tag: categoryTag(1), bar: 'bg-series-1' },
  Agent: { tag: categoryTag(2), bar: 'bg-series-2' },
  Edit: { tag: categoryTag(4), bar: 'bg-series-4' },
  Write: { tag: categoryTag(6), bar: 'bg-series-6' },
  Grep: { tag: categoryTag(7), bar: 'bg-series-7' },
  Glob: { tag: categoryTag(7), bar: 'bg-series-7' },
};

export function toolColours(name: string): ToolColours {
  return TOOLS[name] ?? { tag: OTHER_TAG, bar: 'bg-series-other' };
}
