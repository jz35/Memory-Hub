import {t} from '../../i18n';
import {useLayoutEffect, useRef, useState} from 'react';
import {api, changeCollaborationTask, params} from '../../api/client';
import type {CollaborationCapability, Conversation, ConversationPage} from '../../api/types';
import {useCollaboration, useTask} from './useCollaboration';
import {Icon} from '../../components/Icon';
import {columnFor, columns, filterTasks, labels, taskKey, type Filter, type Task, type TaskDetailData} from './boardModel';
import {StatusMark, TaskCard} from './TaskCard';
import {TaskDetail, type TaskAction} from './TaskDetail';
import './collaboration.css';

type Props = {
  tasks?: readonly TaskDetailData[];
  capabilities?: Record<string,CollaborationCapability>;
  openSource?: (projectId:string, session:Conversation) => void;
  openSettings?: (projectId:string) => void;
  projects: readonly {id: string; name: string}[];
  projectId: string;
  onProject?: (id: string) => void;
  onAction?: (task: TaskDetailData, action: TaskAction) => Promise<void>;
};

export function CollaborationBoard({tasks, projects, projectId, onProject, onAction, capabilities, openSource, openSettings}: Props) {
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<Filter>('board');
  const [selected, setSelected] = useState<Task>();
  const restore = useRef<{button: HTMLButtonElement; scroll: number} | null>(null);
  const search = useRef<HTMLInputElement>(null);
  const live = useCollaboration(projects,projectId,filter,query,!tasks && !selected);
  const preview = selected && tasks?.find(task => taskKey(task) === taskKey(selected));
  const visible = tasks ? filterTasks(tasks,projectId,filter,query) : live.data?.items ?? [];
  const capability = capabilities?.[projectId];
  const back = () => { setSelected(undefined); live.refresh(); };
  const history = filter !== 'board';

  useLayoutEffect(() => {
    if (selected || !restore.current) return;
    const {button, scroll} = restore.current;
    restore.current = null;
    window.scrollTo(0, scroll);
    (button.isConnected ? button : search.current)?.focus({preventScroll: true});
  }, [selected]);

  function card(task: Task) {
    return <TaskCard key={taskKey(task)} task={task} history={history} open={button => {
      restore.current = {button, scroll: window.scrollY};
      setSelected(task);
    }}/>;
  }

  return <section className="cb" aria-label={t("协作看板", "Board")}>
    <div hidden={!!selected}>
      <div className="cb-toolbar">
        <div className="cb-switch">
          <button aria-pressed={!history} onClick={() => setFilter('board')}>{t("看板", "Board")}</button>
          <button aria-pressed={history} onClick={() => setFilter('history')}>{t("历史记录", "History")}</button>
        </div>
        {onProject && <select aria-label={t("项目范围", "Project scope")} value={projectId} onChange={e => onProject(e.target.value)}>
          <option value="">{t("全部项目", "All projects")}</option>
          {projects.map(project => <option key={project.id} value={project.id}>{project.name}</option>)}
        </select>}
        {history && <select aria-label={t("历史状态", "History status")} value={filter} onChange={e => setFilter(e.target.value as Filter)}>
          <option value="history">{t("全部状态", "All statuses")}</option>
          <option value="completed">{t("已完成", "Completed")}</option><option value="failed">{t("失败", "Failed")}</option><option value="cancelled">{t("已取消", "Cancelled")}</option>
        </select>}
        <label className="cb-search"><Icon name="search"/>
          <input ref={search} type="search" aria-label={t("搜索协作任务", "Search tasks")} placeholder={t("搜索任务、编号或 Agent", "Search tasks, IDs or agents")}
            maxLength={200} value={query} onChange={e => setQuery(e.target.value)}/>
        </label>
      </div>
      {capability && capability.status !== 'ready' && <p className="cb-hint">{capability.reason}
        <button className="cb-link" onClick={() => openSettings?.(projectId)}>{t("前往项目设置", "Open project settings")}</button></p>}
      {!!live.data?.errors.length && <p role="alert">{t("以下项目暂时无法读取：", "Could not load these projects: ")}{live.data.errors.join('、')}</p>}
      <div className="cb-count" role="status">
        {history ? t("历史记录", "History") : t("进行中与近 7 天完成", "Active and completed in the last 7 days")} · {visible.length} {t("项", " tasks")}{live.data?.more ? t("（还有更多）", " (more available)") : ''}
      </div>
      {live.failed ? <p role="alert">{t("读取失败，请检查项目是否已暂停或重新登录。", "Check whether the project is paused or sign in again.")}
        <button className="button" onClick={live.refresh}>{t("重试", "Retry")}</button></p> :
      !tasks && !live.data ? <p role="status">{t("正在加载协作任务…", "Loading tasks…")}</p> :
      !visible.length ? <div className="cb-empty">
        <Icon name="inbox"/><h2>{query ? t("没有匹配的任务", "No matching tasks") : t("当前范围没有任务", "No tasks in this view")}</h2>
        <button className="button" onClick={() => {setQuery(''); setFilter('board'); onProject?.('');}}>{onProject ? t("查看全部项目看板", "Show all projects") : t("重置筛选", "Reset filters")}</button>
      </div> : history ? <div className="cb-history">{visible.map(card)}</div> :
        <div className="cb-grid">{columns.map(status => {
          const group = visible.filter(task => columnFor(task) === status);
          return <section key={status} className="cb-lane" data-status={status} aria-label={labels[status]}>
            <h2><StatusMark status={status}/>{labels[status]}<span>{group.length}</span></h2>
            {group.map(card)}
            {!group.length && <p>{t("暂无任务", "No tasks")}</p>}
          </section>;
        })}</div>}
      {live.data?.more && <button className="button" onClick={live.loadMore}>{t("加载更多任务", "Load more tasks")}</button>}
    </div>
    {selected && (preview && onAction ?
      <TaskDetail key={taskKey(selected)} task={preview} back={back} onAction={onAction}/> :
      <LiveDetail key={taskKey(selected)} selected={selected} back={back} openSource={openSource}
        canApprove={capabilities?.[selected.projectId]?.status === 'ready'}/>)}
  </section>;
}

function LiveDetail({selected, back, openSource, canApprove}: {
  selected:Task; back:()=>void; openSource:Props['openSource']; canApprove:boolean;
}) {
  const {projectId, id, project} = selected;
  const {data, failed, refresh} = useTask(projectId,id,project);
  const sourceRequest = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => sourceRequest.current?.abort(), []);
  async function openSession(sessionId:string) {
    sourceRequest.current?.abort();
    const controller = new AbortController();
    sourceRequest.current = controller;
    const page = await api<ConversationPage>('conversations?' + params({
      project_id:projectId, session_id:sessionId, archive_filter:'all', include_subagents:'true',
    }), undefined, controller.signal);
    if (controller.signal.aborted) return;
    const session = page.items.find(item => item.id === sessionId);
    if (!session) throw new Error(t("会话不可用", "Chat unavailable"));
    openSource?.(projectId,session);
  }
  async function apply(task:TaskDetailData, action:TaskAction) {
    if (task.version === undefined) throw new Error(t("请刷新任务版本", "Refresh task version"));
    try {
      await changeCollaborationTask(projectId,id,task.version,action);
    } finally {
      refresh();
    }
  }
  if (!data) return <div>
    <button className="cb-link" onClick={back}>{t("返回看板", "Back to board")}</button>
    {failed ? <p role="alert">{t("任务或事件暂时无法读取。", "Task or events unavailable.")}<button className="button" onClick={refresh}>{t("重试", "Retry")}</button></p>
      : <p role="status">{t("正在读取任务和时间线…", "Loading task and timeline…")}</p>}
  </div>;
  return <TaskDetail task={data} back={back} onAction={apply} openSession={openSession} canApprove={canApprove}/>;
}
