import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import type { ShownGroup } from './seriesView';
import type { ChartColumn } from './StackedColumns';

/** The numbers of a column chart as a table, for reading without colours. */
export function SeriesTable({ caption, stepLabel, columns, groups, format }: {
  caption: string;
  stepLabel: string;
  columns: ChartColumn[];
  groups: ShownGroup[];
  format: (amount: number) => string;
}) {
  return (
    <Table>
      <caption className="mb-1 caption-top text-left text-xs font-medium">{caption}</caption>
      <TableHeader>
        <TableRow>
          <TableHead>{stepLabel}</TableHead>
          {groups.map((group) => <TableHead key={group.key} className="text-right">{group.name}</TableHead>)}
          <TableHead />
        </TableRow>
      </TableHeader>
      <TableBody>
        {columns.map((column) => (
          <TableRow key={column.key}>
            <TableCell className="tabular-nums">{column.tip.title}</TableCell>
            {groups.map((group) => {
              const part = column.parts.find(({ key }) => key === group.key);
              return <TableCell key={group.key} className="text-right tabular-nums">{part ? format(part.amount) : ''}</TableCell>;
            })}
            <TableCell className="text-xs text-muted-foreground">{column.tip.notes.join(' · ')}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
