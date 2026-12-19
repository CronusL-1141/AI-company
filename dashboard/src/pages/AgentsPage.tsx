import { useMemo, useState } from 'react';
import { ChevronLeft, Search } from 'lucide-react';
import { Input } from '@/components/ui/input';
import { LoadingRows } from '@/components/desk/LoadingRows';
import { Textarea } from '@/components/ui/textarea';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useAddressParam } from '@/hooks/useAddressParam';
import { useAgentTemplates, useUpdateAgentTemplate } from '@/api/agentsConfig';
import type { AgentTemplate, AgentTemplateUpdate } from '@/api/agentsConfig';
import { useT, type Translations } from '@/i18n';
import { cn } from '@/lib/utils';

type Texts = Translations['agents'];

const COLOR_OPTIONS = [
  { value: 'purple', label: 'Purple', cls: 'bg-purple-500' },
  { value: 'blue', label: 'Blue', cls: 'bg-blue-500' },
  { value: 'green', label: 'Green', cls: 'bg-green-500' },
  { value: 'yellow', label: 'Yellow', cls: 'bg-yellow-500' },
  { value: 'red', label: 'Red', cls: 'bg-red-500' },
  { value: 'orange', label: 'Orange', cls: 'bg-orange-500' },
  { value: 'pink', label: 'Pink', cls: 'bg-pink-500' },
  { value: 'cyan', label: 'Cyan', cls: 'bg-cyan-500' },
  { value: 'gray', label: 'Gray', cls: 'bg-gray-500' },
];

// The values are the host's tier aliases (each resolves to the newest model of its tier), so no
// label names a version.
const MODEL_OPTIONS = [
  { value: 'fable', labelKey: 'modelFable' },
  { value: 'opus', labelKey: 'modelOpus' },
  { value: 'sonnet', labelKey: 'modelSonnet' },
  { value: 'haiku', labelKey: 'modelHaiku' },
] as const;

const GROUP_ORDER = ['engineering', 'management', 'testing', 'support', 'specialized', 'other'] as const;
type Group = (typeof GROUP_ORDER)[number];
const PREFIX_GROUP: Record<string, Group> = {
  engineering: 'engineering', management: 'management', testing: 'testing', support: 'support',
  specialized: 'specialized', meeting: 'support', team: 'management', tech: 'management',
};

function groupOf(filename: string): Group {
  return PREFIX_GROUP[filename.split('-')[0]] ?? 'other';
}

function swatch(color: string): string {
  return COLOR_OPTIONS.find((option) => option.value === color)?.cls ?? 'bg-muted-foreground';
}

function modelName(model: string, t: Texts): string {
  const option = MODEL_OPTIONS.find((item) => item.value === model);
  return option ? t[option.labelKey] : model;
}

function TemplateRow({ agent, open, onOpen, t }: { agent: AgentTemplate; open: boolean; onOpen: () => void; t: Texts }) {
  return (
    <button type="button" className="d-row d-tpl" data-template-row aria-pressed={open} onClick={onOpen} title={agent.description}>
      <i className={cn('d-swatch', swatch(agent.color))} aria-hidden="true" />
      <span className="d-what">
        <strong className="cut">{agent.name}</strong>
        {agent.description && <small className="cut">{agent.description}</small>}
      </span>
      {agent.model && <span className="d-tag mute" title={modelName(agent.model, t)}>{agent.model}</span>}
    </button>
  );
}

/** One template's fields, saved together; what the save did is said beside the button. */
function TemplateEditor({ agent, onClose, t }: { agent: AgentTemplate; onClose: () => void; t: Texts }) {
  const save = useUpdateAgentTemplate();
  const [draft, setDraft] = useState<AgentTemplateUpdate>(() => ({
    name: agent.name, description: agent.description, model: agent.model, color: agent.color, prompt: agent.prompt,
  }));
  const edit = (field: keyof AgentTemplateUpdate, value: string) => setDraft((was) => ({ ...was, [field]: value }));

  const submit = () => save.mutate({ filename: agent.filename, data: draft });
  // Saved is what the last save sent, while the draft still says the same.
  const sent = save.variables?.data;
  const saved = save.isSuccess && !!sent
    && (Object.keys(draft) as (keyof AgentTemplateUpdate)[]).every((field) => sent[field] === draft[field]);

  return (
    <article className="d-panel d-tpl-edit" aria-label={agent.name}>
      <button type="button" className="d-crumb" onClick={onClose}><ChevronLeft aria-hidden="true" />{t.backToList}</button>
      <header className="d-bar">
        <i className={cn('d-swatch big', swatch(draft.color))} aria-hidden="true" />
        <h2 className="cut" title={agent.filename}>{agent.name}</h2>
        <span className="d-meta end">
          {saved && <span role="status" className="ok">{t.saveSuccess}</span>}
          {save.isError && <span role="alert" className="bad">{t.saveFailed(save.error.message)}</span>}
        </span>
        <button type="button" className="d-btn solid" onClick={submit} disabled={save.isPending}>
          {save.isPending ? t.saving : t.save}
        </button>
      </header>
      <div className="d-tpl-fields">
        {/* One line: a newline would break the file's front matter. */}
        <div className="wide">
          <Label htmlFor="agent-description">{t.fieldDescription}</Label>
          <Input id="agent-description" value={draft.description} onChange={(e) => edit('description', e.target.value)} placeholder={t.descPlaceholder} />
        </div>
        <div>
          <Label htmlFor="agent-model">{t.fieldModel}</Label>
          <Select value={draft.model} onValueChange={(value) => edit('model', value ?? '')}>
            <SelectTrigger id="agent-model" className="w-full">
              <SelectValue placeholder={t.fieldModel}>{(value: string) => modelName(value, t)}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {MODEL_OPTIONS.map((option) => <SelectItem key={option.value} value={option.value}>{t[option.labelKey]}</SelectItem>)}
            </SelectContent>
          </Select>
        </div>
        <div>
          <Label htmlFor="agent-color">{t.fieldColor}</Label>
          <Select value={draft.color} onValueChange={(value) => edit('color', value ?? '')}>
            <SelectTrigger id="agent-color" className="w-full"><SelectValue placeholder={t.fieldColor} /></SelectTrigger>
            <SelectContent>
              {COLOR_OPTIONS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  <span className="flex items-center gap-2"><i className={cn('d-swatch', option.cls)} aria-hidden="true" />{option.label}</span>
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="wide">
          <Label htmlFor="agent-prompt">{t.fieldPrompt}</Label>
          <Textarea id="agent-prompt" value={draft.prompt} onChange={(e) => edit('prompt', e.target.value)} placeholder={t.promptPlaceholder}
            rows={18} className="resize-y font-mono text-sm" />
        </div>
      </div>
    </article>
  );
}

/**
 * /agents: the agent templates, by group, and the one opened beside them to edit. The open template
 * is in the address.
 */
export function AgentsPage() {
  const t = useT().agents;
  const { data, isLoading, error } = useAgentTemplates();
  const agents = useMemo(() => data?.data ?? [], [data?.data]);
  const [search, setSearch] = useState('');
  const [openName, setOpenName] = useAddressParam('template');
  const opened = agents.find((agent) => agent.filename === openName) ?? null;

  const groups = useMemo(() => {
    const needle = search.trim().toLowerCase();
    const shown = needle
      ? agents.filter((agent) => agent.name.toLowerCase().includes(needle) || agent.description.toLowerCase().includes(needle))
      : agents;
    return GROUP_ORDER.map((group) => [group, shown.filter((agent) => groupOf(agent.filename) === group)] as const)
      .filter(([, members]) => members.length > 0);
  }, [agents, search]);

  return (
    <div className={cn('d-page d-agents', opened && 'reading')}>
      <div className="d-bar">
        <label className="d-search">
          <Search aria-hidden="true" />
          <input type="search" value={search} placeholder={t.searchPlaceholder} aria-label={t.searchPlaceholder}
            onChange={(event) => setSearch(event.target.value)} />
        </label>
        <span className="d-meta num end">{t.count(agents.length)}</span>
      </div>
      <div className="d-read">
        {/* Where there is no room for both, the list steps aside for the opened template (pages.css). */}
        <nav className="d-panel d-tpl-list" aria-label={t.listLabel}>
          {isLoading && <LoadingRows height="h-11" />}
          {error && <p role="alert" className="d-trouble inline">{t.loadFailed(error.message)}</p>}
          {data?.problem && <p role="alert" className="d-note">{data.problem}</p>}
          {!isLoading && !error && agents.length === 0 && <p className="d-none">{t.noAgents}</p>}
          {groups.map(([group, members]) => (
            <section key={group} className="d-block" aria-label={t.groups[group]}>
              {groups.length > 1 && <h3>{t.groups[group]}<span className="num"> {members.length}</span></h3>}
              <div className="d-rows">
                {members.map((agent) => (
                  <TemplateRow key={agent.filename} agent={agent} open={agent.filename === openName}
                    onOpen={() => setOpenName(agent.filename)} t={t} />
                ))}
              </div>
            </section>
          ))}
        </nav>
        {opened && <TemplateEditor key={opened.filename} agent={opened} onClose={() => setOpenName('')} t={t} />}
      </div>
    </div>
  );
}
