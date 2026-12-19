import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';

/**
 * The machine picker of the header, in its own chunk: the header is on every page, the kit's select
 * only on the pages that offer a choice of machine.
 */
export function NodeSelect({ value, choices, name, label, onChoose }: {
  value: string;
  choices: string[];
  /** How a choice reads; `*` is every machine. */
  name: (choice: string) => string;
  label: string;
  onChoose: (value: string | null) => void;
}) {
  return (
    <Select value={value} onValueChange={onChoose}>
      <SelectTrigger size="sm" className="max-w-44" aria-label={label} title={label}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {['*', ...choices].map((choice) => <SelectItem key={choice} value={choice}>{name(choice)}</SelectItem>)}
      </SelectContent>
    </Select>
  );
}
