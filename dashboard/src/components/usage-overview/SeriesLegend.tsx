import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { useT } from '@/i18n';
import { cn } from '@/lib/utils';
import { FigureList } from './FigureList';
import { hostName, type ShownGroup } from './seriesView';

/** What each colour is, by host where the groups have one; pressing an entry singles it out. */
export function SeriesLegend({ groups, withoutNumber, only, onOnly }: {
  groups: ShownGroup[];
  /** Keys of the groups none of whose usage has a number in the measure shown. */
  withoutNumber: Set<string>;
  only: string | null;
  onOnly: (key: string | null) => void;
}) {
  const t = useT();
  const hosts = [...new Set(groups.map((group) => group.harness))];
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-1 text-xs text-muted-foreground">
      {hosts.map((harness) => (
        <div key={harness ?? ''} className="flex flex-wrap items-center gap-x-1">
          {harness !== null && <span className="mr-1 font-medium text-foreground">{hostName(t, harness)}</span>}
          {groups.filter((group) => group.harness === harness).map((group) => (
            <Tooltip key={group.key}>
              <TooltipTrigger
                render={<button type="button" aria-pressed={group.key === only} />}
                onClick={() => onOnly(group.key === only ? null : group.key)}
                className={cn(
                  'inline-flex items-center gap-1.5 rounded px-1.5 py-0.5 transition-opacity hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
                  only !== null && only !== group.key && 'opacity-50',
                  only === group.key && 'bg-muted text-foreground',
                )}
              >
                <i className="inline-block size-2.5 rounded-[3px]" style={{ background: group.fill }} />
                {group.name}{withoutNumber.has(group.key) && ' △'}
              </TooltipTrigger>
              <TooltipContent>
                {group.holds.length > 0 ? <FigureList figures={group.holds} /> : t.usageOverview.legendHint}
              </TooltipContent>
            </Tooltip>
          ))}
        </div>
      ))}
    </div>
  );
}
