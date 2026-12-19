import { useContext, useState } from 'react';
import { ExternalLink } from 'lucide-react';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { useTeamTemplates } from '@/api/teamTemplates';
import { ModelSelect } from '@/components/shared/ModelSelect';
import { FoldBox, FoldToggle } from '@/components/desk/Fold';
import { useAvailableModels, useDefaultModel, useSetDefaultModel } from '@/api/models';
import { LanguageContext, type LanguageMode, useT } from '@/i18n';
import { SessionLaunchCard } from '@/components/settings/SessionLaunchCard';
import { DesktopSettingsCard } from '@/components/settings/DesktopSettingsCard';
import { ServiceFacts } from '@/components/settings/ServiceFacts';
import { WakePushCard } from '@/components/settings/WakePushCard';
import { useSchemeChoice } from '@/hooks/useScheme';
import { SCHEME_CHOICES, type SchemeChoice } from '@/lib/scheme';

const REPOSITORY = 'https://github.com/CronusL-1141/AI-company';

/** Language and colours: both take effect at once. */
function LookPanel() {
  const t = useT().settings;
  const langCtx = useContext(LanguageContext);
  const languageLabels: Record<LanguageMode, string> = { follow: t.langFollow, zh: '中文', en: 'English' };
  const [scheme, chooseScheme] = useSchemeChoice();
  const schemeLabels: Record<SchemeChoice, string> = { system: t.schemeSystem, light: t.schemeLight, dark: t.schemeDark };
  return (
    <section className="d-panel" aria-labelledby="settings-look">
      <h2 id="settings-look" className="d-head">{t.lookTitle}</h2>
      <div className="d-setrows">
        <div className="d-setrow">
          <div className="what">
            <label id="language-label" title={t.langPreferenceHint}>{t.interfaceLang}</label>
            {langCtx?.isSaving && <span role="status" className="sub">{t.langSaving}</span>}
            {langCtx?.error && (
              <span role="alert" className="sub bad">{langCtx.error === 'save' ? t.langSaveFailed : t.langLoadFailed}</span>
            )}
          </div>
          <div className="how">
            <Select value={langCtx?.mode ?? 'follow'} onValueChange={(value) => value && langCtx?.switchLang(value as LanguageMode)}
              disabled={langCtx?.isLoading || langCtx?.isSaving}>
              <SelectTrigger className="w-44" aria-labelledby="language-label">
                {/* The closed trigger shows the item's label, not the stored value. */}
                <SelectValue>{(value: string) => languageLabels[value as LanguageMode] ?? value}</SelectValue>
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="follow">{languageLabels.follow}</SelectItem>
                <SelectItem value="zh">{languageLabels.zh}</SelectItem>
                <SelectItem value="en">{languageLabels.en}</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>
        <div className="d-setrow">
          <div className="what">
            <label id="scheme-label">{t.appearance}</label>
            <p id="scheme-hint" className="sub">{t.schemeHint}</p>
          </div>
          <div className="how">
            <Select value={scheme} onValueChange={(value: string | null) => value && chooseScheme(value as SchemeChoice)}>
              <SelectTrigger className="w-44" aria-labelledby="scheme-label" aria-describedby="scheme-hint">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {SCHEME_CHOICES.map((choice) => <SelectItem key={choice} value={choice}>{schemeLabels[choice]}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
        </div>
      </div>
    </section>
  );
}

/** The model new Claude Code sessions start with, and the models this computer has seen. */
function ModelPanel() {
  const all = useT();
  const t = all.settings;
  const { data: available } = useAvailableModels();
  const { data: chosen } = useDefaultModel();
  const setDefault = useSetDefaultModel();
  const models = (available?.data ?? []).filter((model) => !model.alias);
  const current = chosen?.data?.model ?? '';
  const locale = useContext(LanguageContext)?.lang === 'en' ? 'en-US' : 'zh-CN';
  return (
    <section className="d-panel" aria-labelledby="settings-model">
      <h2 id="settings-model" className="d-head">{t.modelTitle}</h2>
      <div className="d-setrows">
        <div className="d-setrow">
          <div className="what">
            <strong>{t.defaultModel}</strong>
            <span className="sub">{t.defaultModelNote}</span>
            {setDefault.isSuccess && <span role="status" className="sub ok">{t.modelSavedHint}</span>}
            {setDefault.isError && <span role="alert" className="sub bad">{t.modelSaveFailed(setDefault.error.message)}</span>}
          </div>
          <div className="how">
            <div className="w-72 max-w-full"><ModelSelect value={current} onChange={(model) => setDefault.mutate(model)} /></div>
            {current && (
              <button type="button" className="d-btn" disabled={setDefault.isPending} onClick={() => setDefault.mutate('')}>
                {t.restoreCcDefault}
              </button>
            )}
          </div>
        </div>
      </div>
      <FoldBox label={<span className="num">{t.modelsSeen(models.length)}</span>}>
        <div className="d-list d-fold-body">
          {models.map((model) => (
            <div key={model.model} className="d-list-item row">
              <span className="font-mono">{model.model}</span>
              <span className="sub end">{t.modelSeenMeta(model.file_count, new Date(model.last_seen_ts * 1000).toLocaleDateString(locale))}</span>
            </div>
          ))}
          {models.length === 0 && <p className="d-list-item sub">{t.noRecords}</p>}
          <p className="d-list-item sub">{t.modelScope}</p>
        </div>
      </FoldBox>
    </section>
  );
}

/** The ready-made teams; read when opened. */
function TemplatesPanel() {
  const all = useT();
  const t = all.settings;
  const [open, setOpen] = useState(false);
  const { data: templates, isLoading } = useTeamTemplates(open);
  return (
    <section className="d-panel" aria-labelledby="settings-templates">
      <FoldToggle open={open} onToggle={() => setOpen(!open)}>
        <span id="settings-templates">{t.templatesTitle}{templates ? ` ${templates.length}` : ''}</span>
      </FoldToggle>
      {open && isLoading && <p className="d-none">{all.common.loading}</p>}
      {open && !isLoading && !templates?.length && <p className="d-none">{t.noTemplates}</p>}
      {open && Boolean(templates?.length) && (
        <div className="d-list">
          {templates!.map((template) => (
            <div key={template.id} className="d-list-item">
              <p className="flex flex-wrap items-center gap-2">
                <strong>{template.name}</strong>
                <span className="d-tag mute">{t.membersUnit(template.members.length)}</span>
              </p>
              {template.description && <p className="sub">{template.description}</p>}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

/** What is running here, read from the service; what it is built from, folded. */
function AboutPanel() {
  const t = useT().settings;
  return (
    <section className="d-panel" aria-labelledby="settings-about">
      <h2 id="settings-about" className="d-head">{t.aboutTitle}</h2>
      <ServiceFacts />
      <FoldBox label={t.stackTitle}>
        <dl className="d-setfacts d-fold-body">
          <div><dt>{t.techStack}</dt><dd>FastAPI + React + SQLite</dd></div>
          <div><dt>{t.python}</dt><dd>3.12+</dd></div>
          <div><dt>{t.nodejs}</dt><dd>18+</dd></div>
          <div><dt>{t.license}</dt><dd>MIT License</dd></div>
          <div><dt>{t.coreDeps}</dt><dd>{[t.depLangGraph, t.depFastAPI, t.depReact, t.depDB, t.depZustand].join('；')}</dd></div>
          <div><dt>GitHub</dt><dd><a className="inline-flex items-center gap-1 underline underline-offset-2" href={REPOSITORY} target="_blank" rel="noopener noreferrer">
            {REPOSITORY.replace('https://', '')}<ExternalLink className="h-3.5 w-3.5" aria-hidden="true" /></a></dd></div>
        </dl>
      </FoldBox>
    </section>
  );
}

/**
 * /settings: what people change here, most used first, one panel a subject. Every switch saves
 * on its own and says so; nothing waits for a save button.
 */
export function SettingsPage() {
  return (
    <div className="d-page d-settings">
      <LookPanel />
      <WakePushCard />
      <SessionLaunchCard />
      <ModelPanel />
      <DesktopSettingsCard />
      {/* The desktop's own updates join here as a panel of their own (another task). */}
      <TemplatesPanel />
      <AboutPanel />
    </div>
  );
}
