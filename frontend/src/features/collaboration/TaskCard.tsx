import {t} from '../../i18n';
import {AgentIcon} from '../../components/AgentIcon';
import {Icon} from '../../components/Icon';
import {columnFor, labels, type Status, type Task} from './boardModel';

const marks: Record<Status, string> = {
  attention: 'M12 7v6m0 3v1', queued: 'M12 6v6l4 2', running: 'M9 7l7 5-7 5Z',
  review: 'M6 12q6-9 12 0-6 9-12 0Zm6 0h.01', integration: 'M8 8l4 4v5m0-5 4-4',
  completed: 'm7 12 3 3 7-7', failed: 'M8 8l8 8m0-8-8 8', cancelled: 'M6 18 18 6',
};

export function StatusMark({status}: {status: Status}) {
  return <svg className="cb-mark" viewBox="0 0 24 24" strokeWidth="1.8" stroke="currentColor"
    fill="none" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <circle cx="12" cy="12" r="10" strokeDasharray={status === 'queued' ? '3 3' : undefined}/>
    <path d={marks[status]}/>
  </svg>;
}

export function TaskCard({task, open, history}: {task: Task; open: (button: HTMLButtonElement) => void; history: boolean}) {
  const status = columnFor(task);
  return <button className="cb-card" data-status={status} onClick={event => open(event.currentTarget)}>
    <span className="cb-kicker"><span>{task.project}</span><span>#{task.id.slice(0,8)}</span></span>
    <strong>{task.goal}</strong>
    <span className="cb-agents">
      <AgentIcon tool={task.lead} label={task.lead} size={14} glyphOnly/>
      <span>{task.lead}</span>
      <Icon name="arrow"/>
      <AgentIcon tool={task.worker} label={task.worker} size={14} glyphOnly/>
      <span>{task.worker}</span>
    </span>
    <span className="cb-action">{history && labels[status] + ' · '}{task.action}</span>
    <span className="cb-meta">
      <span>{task.elapsed}</span><span>{task.reworks ? t("返工 ", "Rework ") + task.reworks + (task.limit === null ? '' : '/' + (task.limit ?? 2)) : t("首轮", "First pass")}</span>
    </span>
  </button>;
}
