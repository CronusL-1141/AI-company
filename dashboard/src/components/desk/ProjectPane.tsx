import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import type { Overview } from '@/api/overview';
import { useT } from '@/i18n';
import { Bot } from './Bot';
import { figures, pickHref, sessionDoing, sinceStart, span } from './deskModel';
import { SessionName } from './SessionName';

const DAY_MS = 86_400_000;
const FIGURES = [['done', 's-done'], ['doing', 's-doing'], ['stuck', 's-stuck'], ['todo', 's-todo']] as const;

/** The four figures as one bar; none when a figure was not read, for a bar cannot leave one out. */
function Pieces({ counts, label }: { counts: ReturnType<typeof figures>; label: string }) {
  const values = FIGURES.map(([key, piece]) => [counts[key], piece] as const);
  if (values.some(([value]) => value === null)) return null;
  const shown = values.filter(([value]) => value);
  return (
    <span className={shown.length ? 'd-pcs' : 'd-pcs empty'} role="img" aria-label={label}>
      {shown.map(([value, piece]) => <i key={piece} className={piece} style={{ flex: `${value} 0 0` }} />)}
    </span>
  );
}

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="d-block">
      <h3>{title}</h3>
      <div className="d-cells">{children}</div>
    </div>
  );
}

/** A picked project: where its tasks stand, who is at work in it, what is stuck and what comes next. */
export function ProjectPane({ projectId, overview, now }: { projectId: string; overview: Overview; now: number }) {
  const desk = useT().desk;
  const project = overview.projects.find((p) => p.project_id === projectId);
  const counts = figures(overview, projectId);
  const shown = (value: number | null) => (value === null ? '—' : String(value));
  const sessions = overview.sessions?.filter((s) => s.project_id === projectId) ?? [];
  const blocked = overview.blocked?.filter((task) => task.project_id === projectId) ?? [];
  const next = overview.next?.filter((task) => task.project_id === projectId) ?? [];
  if (!project) return null;
  return (
    <>
      <header>
        <div className="d-ttl"><h2>{project.name}</h2></div>
        <Link className="d-btn" to={`/projects/${encodeURIComponent(projectId)}`}>{desk.openProject}</Link>
      </header>
      <div className="d-state">
        <dl>
          {FIGURES.map(([key, piece]) => (
            <div key={key} className={counts[key] ? undefined : 'nil'}>
              <dd className="num">{shown(counts[key])}</dd>
              <dt><i className={piece} />{desk.figures[key]}</dt>
            </div>
          ))}
        </dl>
        <Pieces
          counts={counts}
          label={desk.figuresLabel(shown(counts.done), shown(counts.doing), shown(counts.stuck), shown(counts.todo))}
        />
      </div>
      {(sessions.length > 0 || blocked.length > 0 || next.length > 0) && (
        <div className="d-sides">
          {sessions.length > 0 && (
            <div>
              <Block title={desk.running}>
                {sessions.map((session) => (
                  <Link key={session.session_id} className="d-cell" to={pickHref({ kind: 'session', id: session.session_id })}>
                    <Bot harness={session.harness} />
                    <span className="d-what">
                      <strong className="cut"><SessionName session={session} /></strong>
                      <small className="num">
                        {[sessionDoing(session, desk), sinceStart(session, now, desk)].filter(Boolean).join(' · ')}
                      </small>
                    </span>
                  </Link>
                ))}
              </Block>
            </div>
          )}
          {(blocked.length > 0 || next.length > 0) && (
            <div>
              {blocked.length > 0 && (
                <Block title={desk.stuckBlock}>
                  {blocked.map((task) => (
                    <div key={task.id} className="d-cell">
                      <span className="d-what">
                        <strong className="cut">{task.title}</strong>
                        {task.reason && <small className="cut">{task.reason}</small>}
                      </span>
                      <span className="d-tag bad num">{span(task.blocked_days * DAY_MS, desk)}</span>
                    </div>
                  ))}
                </Block>
              )}
              {next.length > 0 && (
                <Block title={desk.next}>
                  {next.map((task) => <div key={task.id} className="d-next"><strong className="cut">{task.title}</strong></div>)}
                </Block>
              )}
            </div>
          )}
        </div>
      )}
    </>
  );
}
