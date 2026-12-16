import {useEffect, useState} from 'react';
import {api, date, params} from '../../api/client';
import {sessionToolLabels, type Conversation, type Overview, type Project} from '../../api/types';

type Props = {
  project: Project;
  agentLabels: Record<string, string>;
  revision: number;
  openTopic: (topicId: string) => void;
  openConversation: (conversation: Conversation) => void;
  openSettings: () => void;
  resume: () => void;
  busy: boolean;
};

export function ProjectOverview({project, agentLabels, revision, openTopic, openConversation, openSettings, resume, busy}: Props) {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!project.enabled) return;
    let active = true;
    setError('');
    void api<Overview>('overview?' + params({
      project_id: project.id, utc_offset_minutes: -new Date().getTimezoneOffset(),
    })).then(result => {
      if (active) setOverview(result);
    }).catch(reason => {
      if (active) setError(reason.message);
    });
    return () => {active = false;};
  }, [project.id, project.enabled, project.content_version, revision]);

  if (!project.enabled) return <div className="empty-panel">
    <h2>项目已暂停</h2>
    <button className="button" disabled={busy} onClick={resume}>恢复项目</button>
  </div>;
  if (error) return <p className="notice error" role="alert">{error}</p>;
  if (!overview) return <p className="overview-loading" role="status">正在读取项目概览…</p>;
  const max = Math.max(1, ...overview.daily_conversations.map(day => day.session_count));
  return <section className="project-overview">
    <section className="settings-block overview-activity">
      <div className="overview-section-header">
        <h2>近 7 天会话活动</h2>
        <button className="text-button" onClick={openSettings}>{overview.candidate_count} 个主题待确认 →</button>
      </div>
      <ol className="activity-chart" aria-label="每天的活跃主会话数">
        {overview.daily_conversations.map(({day, session_count}) => <li key={day} title={`${day} · ${session_count} 个活跃会话`}>
          <span className={'activity-count' + (session_count === 0 ? ' zero' : '')} aria-label={session_count + ' 个活跃会话'}>{session_count}</span>
          <div className="activity-track" aria-hidden="true">
            <span style={{height: Math.round(100 * session_count / max) + '%'}}/>
          </div>
          <time dateTime={day}>{day.slice(5)}</time>
        </li>)}
      </ol>
    </section>
    <section className="settings-block overview-topics">
      <h2>活跃主题</h2>
      {overview.active_topics.length ? <ul className="overview-list">{overview.active_topics.map(topic =>
        <li key={topic.id}><button onClick={() => openTopic(topic.id)}>
          <strong className="overview-item-title">{topic.name}</strong>
          <small>{topic.session_count} 个会话 · {date(topic.last_at)}</small>
        </button></li>
      )}</ul> : <p className="muted">近 7 天暂无已关联的活跃主题。</p>}
    </section>
    <section className="settings-block overview-recent">
      <h2>最近会话</h2>
      {overview.recent_conversations.length ? <ul className="overview-list">
        {overview.recent_conversations.map(conversation =>
          <li key={conversation.id}><button onClick={() => openConversation(conversation)}>
            <strong className="overview-item-title">{conversation.preview || '会话记录'}</strong>
            <small className="overview-item-meta"><span className={'tool-badge ' + conversation.tool}>{agentLabels[conversation.tool] || sessionToolLabels[conversation.tool] || conversation.tool}</span><span>{conversation.turns} 轮提问 · {date(conversation.latest_at)}</span></small>
          </button></li>
        )}
      </ul> : <p className="muted">采集到会话后会显示在这里。</p>}
    </section>
  </section>;
}
