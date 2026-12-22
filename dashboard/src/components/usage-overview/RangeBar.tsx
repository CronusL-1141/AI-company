import { useState, type FormEvent } from 'react';
import { CalendarDays, X } from 'lucide-react';
import { SegmentedControl } from '@/components/shared/SegmentedControl';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { useLang, useT } from '@/i18n';
import {
  dayCount, daysBetween, pickable, RANGE_PRESETS,
  type DayRange, type RangePreset, type RecordedDays, type UsageRange,
} from '@/lib/usageRange';
import { cn } from '@/lib/utils';
import { calendarNames } from './calendarNames';
import { daysText } from './rangeText';

/** No preset is pressed while days are picked. */
const PICKED = 'picked';

/**
 * The time the whole page counts: a preset, or days of one's own. Beside it, which days that is. It
 * stays in reach while the page scrolls, and keeps its height, so nothing below it moves with a choice.
 */
export function RangeBar({ range, days, recorded, onRange, onClear }: {
  range: UsageRange;
  /** The days it covers, and those that can be picked: once the service has said what today is. */
  days: DayRange | null;
  recorded: RecordedDays | null;
  onRange: (range: UsageRange) => void;
  /** Back from picked days to the preset before them. */
  onClear: () => void;
}) {
  const t = useT();
  const text = t.usageOverview;
  const names = calendarNames(useLang());
  const picked = typeof range === 'string' ? null : range;
  const covered = days && recorded ? pickable(days, recorded) : null;
  return (
    <div className="sticky top-0 z-10 -my-1.5 flex flex-wrap items-center gap-2.5 py-1.5 backdrop-blur-2xl">
      <SegmentedControl<RangePreset | typeof PICKED> label={text.rangeLabel}
        value={typeof range === 'string' ? range : PICKED} onChange={(value) => value !== PICKED && onRange(value)}
        options={RANGE_PRESETS.map((value) => ({ value, label: text.presets[value] }))} />
      {/* One width whatever it says: whether it fits beside the presets does not change with the choice. */}
      <div className="flex flex-[1_0_300px] items-center gap-2.5">
        <DatesPicker label={picked ? daysText(picked, t, names) : text.customDates} picked={picked !== null}
          days={covered} recorded={recorded} onDays={onRange} />
        {picked && (
          <Button variant="secondary" size="icon-xs" className="-ml-1 rounded-full" aria-label={text.clearDates} title={text.clearDates} onClick={onClear}>
            <X aria-hidden="true" />
          </Button>
        )}
        <span className="text-xs whitespace-nowrap text-foreground/80 tabular-nums" aria-live="polite">
          {covered && range !== '24h' && (picked ? text.days(dayCount(covered)) : text.stretch(covered.first, covered.last))}
        </span>
      </div>
    </div>
  );
}

/** Two dates to pick, within what is on record. */
function DatesPicker({ label, picked, days, recorded, onDays }: {
  label: string;
  picked: boolean;
  /** Where the two start out. */
  days: DayRange | null;
  recorded: RecordedDays | null;
  onDays: (days: DayRange) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger disabled={days === null}
        className={cn(
          'inline-flex cursor-pointer items-center gap-1.5 rounded-lg border bg-card px-2.5 py-1 text-xs whitespace-nowrap tabular-nums transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none aria-expanded:bg-muted disabled:cursor-default disabled:opacity-50',
          picked && 'border-foreground',
        )}>
        <CalendarDays className="size-3.5" aria-hidden="true" />{label}
      </PopoverTrigger>
      <PopoverContent>
        {days && recorded?.first && (
          <DatesForm days={days} earliest={recorded.first} latest={recorded.today}
            onCancel={() => setOpen(false)} onDays={(chosen) => { setOpen(false); onDays(chosen); }} />
        )}
      </PopoverContent>
    </Popover>
  );
}

function DatesForm({ days, earliest, latest, onDays, onCancel }: {
  days: DayRange;
  earliest: string;
  latest: string;
  onDays: (days: DayRange) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const text = t.usageOverview;
  const [first, setFirst] = useState(days.first);
  const [last, setLast] = useState(days.last);
  // The browser holds back a form with a date that is missing or outside of these two, and says why.
  const field = { type: 'date', min: earliest, max: latest, required: true, className: 'w-auto' };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onDays(daysBetween(first, last));
  };
  return (
    <form className="grid gap-3" onSubmit={submit}>
      <div className="flex flex-wrap items-center gap-2">
        <Input {...field} aria-label={text.firstDay} value={first} onChange={(event) => setFirst(event.target.value)} />
        {text.datesBetween}
        <Input {...field} aria-label={text.lastDay} value={last} onChange={(event) => setLast(event.target.value)} />
      </div>
      <div className="flex justify-end gap-2">
        <button type="button" className="d-btn" onClick={onCancel}>{t.common.cancel}</button>
        <button type="submit" className="d-btn solid">{text.showDates}</button>
      </div>
    </form>
  );
}
