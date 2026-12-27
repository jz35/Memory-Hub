import {createPortal} from 'react-dom';
import {t} from '../../i18n';
import {Fragment, useEffect, useState, type Dispatch, type SetStateAction} from 'react';
import {api, params} from '../../api/client';
import {sessionToolLabels, type ArchiveFilter, type Conversation, type ConversationPage, type Discovery, type Message, type Project, type Topic} from '../../api/types';
import {AgentIcon} from '../../components/AgentIcon';
import {scanProgress} from '../../components/scanProgress';
import {ConversationReader, MessageBody} from '../../components/ConversationReader';
import {Icon} from '../../components/Icon';
import {RenameDialog} from '../../components/RenameDialog';
import {RowActions, type RowAction} from '../../components/RowActions';

type Props = {
  chatHost: HTMLDivElement | null;
  selected: Project;
  discovery: Discovery[];
  agentLabels: Record<string, string>;
  projectId: string;
  query: string;
  setQuery: (value: string) => void;
  tool: string;
  setTool: (value: string) => void;
  device: string;
  setDevice: (value: string) => void;
  topic: string;
  setTopic: (value: string) => void;
  topics: Topic[];
  conversations: Conversation[];
  nextOffset: number | null;
  session: Conversation | null;
  snapshot: number;
  archiveFilter: ArchiveFilter;
  setArchiveFilter: (value: ArchiveFilter) => void;
  archiveVersion: number;
  pinVersion: number;
  archiveChanged: () => void;
  includeSubagents: boolean;
  setIncludeSubagents: (value: boolean) => void;
  setSession: Dispatch<SetStateAction<Conversation | null>>;
  messages: Message[];
  cursor: string | null;
  busy: boolean;
  loadingMessages: boolean;
  loadingMore: boolean;
  listReady: boolean;
  deviceName: (id: string) => string;
  date: (value: string) => string;
  setSection: (value: string) => void;
  moreSessions: () => Promise<void>;
  moreMessages: () => Promise<void>;
  run: (action: () => Promise<void>, message?: string, keepReader?: boolean) => Promise<void>;
  act: (body: unknown) => Promise<Record<string, unknown>>;
  linkTopic: (topicId: string, messageId: string) => void;
  setError: (value: string) => void;
  resume: () => void;
  fontSize?: number;
  outlineOpen?: boolean;
  onToggleOutline?: (value?: boolean) => void;
  onChangeFontSize?: (value: number) => void;
};

type SessionCardProps = Pick<Props, 'session' | 'setSession' | 'deviceName' | 'date'> & {toolLabels: Record<string, string>};

function groupLabelFor(conversation: Conversation): string {
  if (conversation.kind === 'main' && conversation.pinned) return t('已置顶', 'Pinned');
  const parsed = Date.parse(conversation.latest_at || '');
  if (!Number.isFinite(parsed)) return t('更早', 'Earlier');
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const dayMs = 86400000;
  if (parsed >= startOfToday) return t('今天', 'Today');
  if (parsed >= startOfToday - dayMs) return t('昨天', 'Yesterday');
  if (parsed >= startOfToday - 7 * dayMs) return t('过去 7 天', 'Past 7 days');
  return t('更早', 'Earlier');
}

function compactDate(value: string, formatter: (v: string) => string): string {
  const parsed = Date.parse(value || '');
  if (!Number.isFinite(parsed)) return formatter(value);
  const now = new Date();
  const d = new Date(parsed);
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (parsed >= startOfToday) return d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false});
  if (parsed >= startOfToday - 86400000) return t('昨天', 'Yesterday');
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

function SessionCard({conversation, session, setSession, deviceName, date, toolLabels}:
  SessionCardProps & {conversation: Conversation}) {
  const active = session?.id === conversation.id;
  const label = toolLabels[conversation.tool] || conversation.tool;
  return <button aria-pressed={active} className={'session-card' + (active ? ' selected' : '')}
    onClick={() => setSession(conversation)}>
    <div className="session-card-head">
      <AgentIcon tool={conversation.tool} label={label} size={15}/>
      <h3>{conversation.preview || t("会话记录", "Chats")}</h3>
      <time title={deviceName(conversation.device_id) + ' · ' + date(conversation.latest_at) + ' · ' + conversation.turns + t(' 轮提问', ' prompts')}>
        {compactDate(conversation.latest_at, date)}
      </time>
    </div>
    <div className="session-meta">
      <span className={'tool-badge ' + conversation.tool}>{label}</span>
      {conversation.kind !== 'main' && <span className="meta-pill">{conversation.kind === 'guardian' ? t("审查", "Review") : t("子任务", "Subtask")}</span>}
      {conversation.kind === 'main' && conversation.pinned && <span className="meta-pill">{t("已置顶", "Pinned")}</span>}
      {conversation.archived && <span className="meta-pill">{t("已归档", "Archived")}</span>}
      {conversation.is_remote && <span className="meta-remote">{deviceName(conversation.device_id)}</span>}
    </div>
    {!!conversation.topic_labels.length && <span className="session-topics">
      {conversation.topic_labels.map(topic => <span key={topic.id}>{topic.name}</span>)}
    </span>}
  </button>;
}

function ChildSessions({projectId, parentId, snapshot, archiveFilter, archiveVersion, archiveChanged, ...cardProps}:
  SessionCardProps & Pick<Props, 'projectId' | 'snapshot' | 'archiveFilter' | 'archiveVersion' | 'archiveChanged'>
    & {parentId: string}) {
  const [items, setItems] = useState<Conversation[]>([]);
  const [offset, setOffset] = useState(0);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError('');
    void api<ConversationPage>('conversations?' + params({
      project_id: projectId, parent_session_id: parentId, snapshot, offset,
      archive_filter: archiveFilter, archive_version: archiveVersion,
    })).then(page => {
      if (!active) return;
      if (page.archive_changed) {archiveChanged(); return;}
      setItems(previous => offset ? [...previous, ...page.items] : page.items);
      setNextOffset(page.next_offset);
    }).catch(reason => {
      if (active) setError(String(reason.message || reason));
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => {active = false;};
  }, [projectId, parentId, snapshot, offset, attempt, archiveFilter, archiveVersion, archiveChanged]);

  return <div className="child-session-list" aria-busy={loading}>
    {items.map(item => <SessionCard key={item.id} conversation={item} {...cardProps}/>)}
    {loading && <p className="muted" role="status">{t("正在读取子任务…", "Loading subtasks…")}</p>}
    {error && <p role="alert">{error} <button className="text-button"
      onClick={() => setAttempt(value => value + 1)}>{t("重试", "Retry")}</button></p>}
    {!loading && !error && nextOffset !== null && <button className="load-more"
      onClick={() => setOffset(nextOffset)}>{t("更多子任务", "More subtasks")}</button>}
    {!loading && !error && !items.length && <p className="muted">{t("当前没有可读取的子任务。", "No readable subtasks.")}</p>}
  </div>;
}

export function ConversationPane({chatHost,
  selected, discovery, agentLabels, projectId, query, setQuery, tool, setTool, device, setDevice, topic, setTopic, topics,
  conversations, nextOffset, session, setSession, messages, cursor, busy, loadingMessages, loadingMore, listReady, deviceName, date,
  setSection, moreSessions, moreMessages, run, act, linkTopic, setError,
  snapshot, includeSubagents, setIncludeSubagents, archiveFilter, setArchiveFilter, archiveVersion, pinVersion, archiveChanged,
  resume, fontSize, outlineOpen,
}: Props) {
  const [expandedParent, setExpandedParent] = useState<{projectId: string; id: string} | null>(null);
  const importing = discovery.filter(source => source.project_id === projectId && source.enabled &&
    (source.counts.pending || source.counts.baseline));
  const toolLabels = {...sessionToolLabels, ...agentLabels};
  const customNames = new Set(Object.values(agentLabels).map(label => label.trim().toLowerCase()));
  const toolFilterOptions = Object.entries(toolLabels).filter(
    ([value]) => !(value === 'antigravity' && customNames.has('antigravity')),
  );
  const cardProps = {session, setSession, deviceName, date, toolLabels};
  const sessionCanSync = session?.tool === 'codex' || session?.tool === 'cursor';
  const currentTopic = topics.find(item => item.id === topic);
  const [rename, setRename] = useState<Conversation | null>(null);
  const [childRevision, setChildRevision] = useState(0);
  const changeArchive = (conversation: Conversation) => {
    const archived = !conversation.archived;
    void run(async () => {
      await act({action: 'session_archive', project_id: projectId, session_id: conversation.id, archived});
      setSession(current => {
        if (!current || (current.id !== conversation.id && current.parent_id !== conversation.id)) return current;
        return archiveFilter === 'all' ? {...current, archived} : null;
      });
    }, archived ? t("对话已归档", "Chat archived") : t("对话已恢复", "Chat restored"), true);
  };
  function actions(conversation: Conversation): RowAction[] {
    return [
      {label: t("重命名", "Rename"), disabled: busy || !conversation.can_rename, run: () => setRename(conversation)},
      {label: conversation.pinned ? t("取消置顶", "Unpin") : t("置顶", "Pin"), disabled: busy, run: () => void run(async () => {
        await act({action: 'session_pin', project_id: projectId, session_id: conversation.id, pinned: !conversation.pinned});
      }, conversation.pinned ? t("已取消对话置顶", "Chat unpinned") : t("对话已置顶", "Chat pinned"), true)},
      {label: conversation.archived ? t("取消归档", "Unarchive") : t("归档", "Archive"), disabled: busy, run: () => changeArchive(conversation)},
    ];
  }
  const renameControl = session?.can_rename &&
    <button className="text-button" disabled={busy}
      onClick={() => setRename(session)}>{t("重命名", "Rename")}</button>;
  const archiveControl = session?.kind === 'main' && <button className="text-button" disabled={busy}
    onClick={() => changeArchive(session)}>
    {session.archived ? t("恢复对话", "Restore chat") : t("归档对话", "Archive chat")}
  </button>;
  if (!selected.enabled) return <div className="empty-panel"><h2>{t("项目已暂停", "Project paused")}</h2><p>{t("恢复后可以继续采集和查询。", "Restore to resume collection and search.")}</p>
    <button className="button" disabled={busy} onClick={resume}>{t("恢复项目", "Resume project")}</button></div>;
  let lastGroup = '';
  const sessionToolLabel = session ? (toolLabels[session.tool] || session.tool) : '';
  return <>
    {rename && <RenameDialog label={t("会话标题", "Chat title")} initial={rename.preview} close={() => setRename(null)}
      save={async title => {
        await act({action: 'session_rename', project_id: projectId, session_id: rename.id, title});
        setSession(current => current?.id === rename.id ? {...current, preview: title} : current);
        if (rename.kind !== 'main') setChildRevision(value => value + 1);
        archiveChanged();
      }}/>}
    {currentTopic && <section className="topic-detail">
      <div>
        <h2>{currentTopic.name}</h2>
        <p>{currentTopic.session_count} {t("个会话", " chats")}{currentTopic.first_at && currentTopic.last_at &&
          <> · {date(currentTopic.first_at)} {t("至", "to")} {date(currentTopic.last_at)}</>}</p>
      </div>
      {currentTopic.representative_question && <p className="topic-question">{currentTopic.representative_question}</p>}
      <p>{t("Agent 可以通过", "Agents can use")} <code>get_topic_context</code> {t("按主题取回上下文。", "to retrieve context by topic.")}</p>
    </section>}
    <section className="conversation-layout">
    {chatHost && createPortal(
    <div className="conversation-list">
      <div className="list-tools">
        <label className="search-box">
          <Icon name="search"/>
          <input aria-label={t("搜索项目对话", "Search project chats")} placeholder={t("搜索项目对话…", "Search project chats…")} value={query} onChange={e => setQuery(e.target.value)}/>
          {query && <button type="button" className="icon-button clear-search" aria-label={t('清除搜索', 'Clear search')} onClick={() => setQuery('')}><Icon name="close"/></button>}
        </label>
        <div className="filter-row">
          <select aria-label={t("按工具筛选", "Filter by tool")} value={tool} onChange={e => setTool(e.target.value)}><option value="">{t("全部工具", "All tools")}</option>{toolFilterOptions.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
          <select aria-label={t("按设备筛选", "Filter by device")} value={device} onChange={e => setDevice(e.target.value)}><option value="">{t("全部设备", "All devices")}</option>{selected.devices.map(id => <option key={id} value={id}>{deviceName(id)}</option>)}</select>
          <select aria-label={t("按主题筛选", "Filter by topic")} value={topic} onChange={e => setTopic(e.target.value)}><option value="">{t("全部主题", "All topics")}</option>{topics.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
        </div>
      </div>
      <div className="sidebar-filter-strip">
        <label className="checkbox session-filter">
          <input type="checkbox" checked={includeSubagents}
            onChange={event => setIncludeSubagents(event.target.checked)}/>
          {t("显示子任务会话", "Show subtask chats")}
        </label>
        <select aria-label={t("对话归档筛选", "Archive filter")} value={archiveFilter}
          onChange={event => setArchiveFilter(event.target.value as ArchiveFilter)}>
          <option value="active">{t("未归档对话", "Active chats")}</option>
          <option value="archived">{t("查看已归档", "Archived chats")}</option>
          <option value="all">{t("包含已归档", "Include archived")}</option>
        </select>
      </div>
      <div className="list-caption">{t("对话记录", "Chat history")} <span>{conversations.length}{nextOffset !== null ? '+' : ''}</span></div>
      <div className="session-list">
        {conversations.map(conversation => {
          const expanded = listReady && expandedParent?.projectId === projectId && expandedParent.id === conversation.id;
          const group = query ? '' : groupLabelFor(conversation);
          const showGroup = !!group && group !== lastGroup;
          if (group) lastGroup = group;
          return <Fragment key={conversation.id}>
            {showGroup && <h6 className="chat-group-label">{group}</h6>}
            <div className="session-entry">
              {conversation.kind === 'main' ? <RowActions label={`${t('对话操作 · ', 'Chat actions · ')}${conversation.preview || t("会话记录", "Chats")}`}
                actions={actions(conversation)}><SessionCard conversation={conversation} {...cardProps}/></RowActions>
                : <SessionCard conversation={conversation} {...cardProps}/>}
              {conversation.subagent_count > 0 && <div className="session-children">
                <button className="text-button" disabled={!listReady} aria-expanded={expanded}
                  onClick={() => setExpandedParent(expanded ? null : {projectId, id: conversation.id})}>
                  {t("含", "Includes")} {conversation.subagent_count} {t("个子任务", " subtasks")}
                </button>
                {expanded && <ChildSessions key={`${snapshot}:${archiveVersion}:${archiveFilter}:${pinVersion}:${childRevision}`}
                  projectId={projectId} parentId={conversation.id} snapshot={snapshot}
                  archiveVersion={archiveVersion} archiveFilter={archiveFilter} archiveChanged={archiveChanged}
                  {...cardProps}/>}
              </div>}
            </div>
          </Fragment>;
        })}
      {!conversations.length && <div className="list-empty"><Icon name="chat"/>
        {query || tool || topic || device ? <><h3>{t("没有匹配的讨论", "No matching chats")}</h3><p>{t("试试其他关键词或筛选条件。", "Try other keywords or filters.")}</p></>
          : archiveFilter === 'archived' ? <h3>{t("暂无已归档对话", "No archived chats")}</h3>
            : selected.conversations > 0 ? <h3>{t("暂无符合当前筛选条件的对话", "No chats match your filters")}</h3>
              : importing.length ? <>
                <h3>{importing.some(source => source.counts.pending) ? t("正在检查日志", "Checking logs")
                  : t("历史记录尚未导入", "History not imported")}</h3>
                {importing.map(source => <p key={source.id}>{toolLabels[source.tool] || source.name || source.tool} · {scanProgress(source.counts)}</p>)}
                <button className="text-button" onClick={() => setSection('tools')}>{t("查看来源与补录历史 →", "View sources and import history →")}</button>
              </>
              : <><h3>{t("等待第一段对话", "Waiting for your first chat")}</h3><p>{t("先接入工具并开启自动发现，新会话会出现在这里。", "Connect a tool and enable discovery to see new chats here.")}</p>
                <button className="text-button" onClick={() => setSection('tools')}>{t("接入工具 →", "Connect tools →")}</button></>}
      </div>}
      {nextOffset !== null && <button className="load-more" disabled={busy || !listReady} onClick={() => void moreSessions()}>{t("更多会话", "More chats")}</button>}</div>
    </div>
    , chatHost)}
    <div className="reader">{session ? <>
      <div className="reader-header">
        <div className="reader-header-inner">
          <h2>{session.preview || t("会话原文", "Transcript")}</h2>
          <div className="reader-meta">
            <AgentIcon tool={session.tool} label={sessionToolLabel} size={16}/>
            <span className={'tool-badge ' + session.tool}>{sessionToolLabel}</span>
            <span className="meta-sep" aria-hidden="true">·</span>
            <time>{date(session.latest_at)}</time>
            <span className="meta-sep" aria-hidden="true">·</span>
            <span>{session.turns} {t('轮对话', 'turns')}</span>
            <div className="reader-header-actions">
              {renameControl}
              {archiveControl}
            </div>
          </div>
          <small className="reader-session-id">{session.id}</small>
        </div>
      </div>
      <ConversationReader scope={projectId + ":" + session.id} key={session.id} messages={messages}
        fontSize={fontSize} outlineOpen={outlineOpen} loading={loadingMessages} hasMore={!!cursor}
        renderMessage={(m, index) => <article className={'message ' + m.role} key={`${m.id}:${m.text_offset || 0}:${index}`}>
          {m.role === 'assistant' ? <div className="message-head assistant-head">
            <AgentIcon tool={session.tool} label={sessionToolLabel} size={22}/>
            <strong>{sessionToolLabel}</strong>
            <time>{date(m.event_at || m.timestamp)}</time>
            <span className="message-origin" title={m.device_id}>{m.is_remote ? t("远端", "Remote") : t("本机", "Local")} · {deviceName(m.device_id)}</span>
          </div> : <div className="message-head user-head">
            <span className="message-origin" title={m.device_id}>{m.is_remote ? t("远端", "Remote") : t("本机", "Local")} · {deviceName(m.device_id)}</span>
            <time>{date(m.event_at || m.timestamp)}</time>
            <strong>{m.role === 'user' ? t("你", "You") : t("工具记录", "Tool records")}</strong>
          </div>}
          <MessageBody text={m.text}/>
          <details className="message-source">
            <summary>{t("来源与引用", "Source & references")}</summary>
            <code>{m.id}</code>
            <p>{m.source}</p>
            {m.time_basis === 'collected_at' && <p>{t("来源时间缺失或无效，显示来源采集时间。", "Source time invalid or missing. Showing capture time.")}</p>}
            {Object.keys(m.evidence || {}).length > 0 && <pre>{JSON.stringify(m.evidence, null, 2)}</pre>}
            <button className="text-button" onClick={() => void navigator.clipboard.writeText(m.id).catch(() => setError(t("复制失败，请手动选择消息 ID", "Copy failed. Select the message ID manually.")))}>{t("复制消息 ID", "Copy message ID")}</button>
            {topics.length > 0 && <select aria-label={t("关联主题 ", "Link topic ") + m.id} defaultValue="" onChange={e => {const id = e.target.value; if (id) linkTopic(id, m.id);}}><option value="">{t("关联到主题…", "Link to topic…")}</option>{topics.map(item => <option value={item.id} key={item.id}>{item.name}</option>)}</select>}
            <button className="text-button danger" onClick={() => void run(async () => {const preview = await act({action: 'delete_preview', project_id: projectId, message_ids: [m.id]}); if (!window.confirm(`${!sessionCanSync ? t("删除本机 Memory Hub 中的这条原文？", "Delete this message from local Memory Hub?") : t("全局删除此条原文？删除会传播到所有已授权的同步设备，并从各端查询与工具证据中移除。", "Delete this message everywhere? This removes it from search and tool evidence on all authorized sync devices.")}${t('会影响 ', ' Affected: ')}${JSON.stringify(preview.messages)}${t('。原始客户端日志仍保留，旧备份按保留期清理。', '. Original client logs remain. Old backups expire under the retention policy.')}${!sessionCanSync ? '' : t("离线设备恢复同步后才会收到删除。", "Offline devices receive deletions when sync resumes.")}`)) return; await act({action: 'delete', project_id: projectId, message_ids: [m.id], confirm: true}); setSession(null);}, t("删除操作已处理", "Deletion processed"))}>{t("删除原文", "Delete message")}</button>
          </details>
        </article>}/>
      {cursor && <div className="reader-more"><button className="load-more" disabled={busy || loadingMore} aria-busy={loadingMore} onClick={() => void moreMessages()}>{loadingMore ? t("正在读取原文…", "Loading more messages…") : t("继续读取原文", "Load more messages")}</button></div>}
    </> : <div className="reader-empty"><Icon name="chat"/><h2>{t("选择一段对话", "Select a chat")}</h2><p>{t("从左侧打开记录，阅读完整原文。", "Open a chat on the left to read the transcript.")}<br/>{t("每条消息都可以查看来源和复制引用。", "Inspect sources and copy references for each message.")}</p></div>}</div>
    </section>
  </>;
}
