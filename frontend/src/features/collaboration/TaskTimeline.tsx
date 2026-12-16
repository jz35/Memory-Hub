import {t} from '../../i18n';
import {useState} from 'react';
import {Icon} from '../../components/Icon';
import type {TaskEvent, Evidence} from './boardModel';

type Props = {events: TaskEvent[]; active?: string; select: (item: Evidence, button:HTMLButtonElement) => void};

export function TaskTimeline({events, active, select}: Props) {
  const [showDiagnostics,setShowDiagnostics] = useState(false);
  const diagnosticCount = events.filter(event => event.diagnostic).length;
  const visible = showDiagnostics ? events : events.filter(event => !event.diagnostic);
  return <section className="cb-log">
    <h3>{t("协作时间线", "Timeline")}</h3>
    {diagnosticCount > 0 && <button className="cb-link" aria-expanded={showDiagnostics}
      onClick={() => setShowDiagnostics(value => !value)}>
      {showDiagnostics ? t("隐藏", "Hide ") : t("显示", "Show ")}{t("诊断记录（", "diagnostics (")}{diagnosticCount}）
    </button>}
    <ol>{visible.map(({seq, actor, time, title, evidence, context}) =>
      <li key={seq}>
        <div className="cb-event"><strong>{actor}</strong><span>#{seq} · {time}</span></div>
        <p>{title}</p>
        {context && <small>{context}</small>}
        {evidence && <button aria-pressed={active === evidence.id} className="cb-link"
          onClick={event => select(evidence,event.currentTarget)}>{evidence.title}<Icon name="arrow"/></button>}
      </li>
    )}</ol>
  </section>;
}
