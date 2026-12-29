import {t} from '../../i18n';
import {useEffect, useRef, useState, type FormEvent} from 'react';
import {api, changeAgentRun, date, getAgentRuns, params} from '../../api/client';
import {sessionToolLabels, type AgentRunPage, type AgentRunStatus, type HandoffDetail,
  type Handoff, type HandoffPage, type HandoffStatus, type HandoffStatusResult, type Project} from '../../api/types';
import {AgentIcon} from '../../components/AgentIcon';
import {Icon} from '../../components/Icon';
import {RenameDialog} from '../../components/RenameDialog';
import {RowActions} from '../../components/RowActions';

const statusLabels: Record<HandoffStatus, string> = {get open() { return t("待接手", "Open"); }, get accepted() { return t("已接手", "Accepted"); }, get done() { return t("已完成", "Completed"); }};
const toolLabel = (tool: string) => sessionToolLabels[tool] || t("来源未知", "Unknown source");
const direction = (from: string, to: string) => `${toolLabel(from)} → ${sessionToolLabels[to] || t("接收方未知", "Unknown recipient")}`;
const handoffRefreshMs = 5000;
const runLabels: Record<AgentRunStatus, string> = {
  get queued() { return t("等待执行", "Queued"); }, get running() { return t("执行中", "Running"); }, get succeeded() { return t("已完成", "Completed"); }, get failed() { return t("失败", "Failed"); },
  get timed_out() { return t("超时", "Timed out"); }, get cancelled() { return t("已取消", "Cancelled"); }, get interrupted() { return t("已中断", "Interrupted"); },
};
const activeRun = (status: AgentRunStatus) => status === 'queued' || status === 'running';

function pathKey(path: string) {
  const normalized = path.replaceAll('\\', '/');
  return /^[a-z]:\//i.test(normalized) || normalized.startsWith('//') ? normalized.toLowerCase() : normalized;
}

function HandoffRuns({project, handoffId}: {project: Project; handoffId: string}) {
  const projectId = project.id;
  const [page, setPage] = useState<AgentRunPage | null>(null);
  const [error, setError] = useState('');
  const [pending, setPending] = useState('');
  const [revision, setRevision] = useState(0);
  const retryIds = useRef(new Map<string, string>());

  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresh = async () => {
      try {
        const result = await getAgentRuns(projectId, handoffId);
        if (active) {
          setPage(result);
          setError('');
          const running = result.items.some(run => activeRun(run.status));
          timer = setTimeout(() => void refresh(), running ? 1500 : 5000);
        }
      } catch (reason) {
        if (active) setError(String(reason instanceof Error ? reason.message : reason));
      }
    };
    void refresh();
    return () => {active = false; clearTimeout(timer);};
  }, [projectId, handoffId, revision]);

  async function change(runId: string, operation: 'cancel' | 'retry', projectPath?: string) {
    setPending(runId);
    setError('');
    try {
      let requestId: string | undefined;
      const requestKey = JSON.stringify([runId, projectPath]);
      if (operation === 'retry') {
        requestId = retryIds.current.get(requestKey) ?? crypto.randomUUID();
        retryIds.current.set(requestKey, requestId);
      }
      await changeAgentRun(projectId, runId, operation, requestId, projectPath);
      if (requestId) retryIds.current.delete(requestKey);
      setRevision(value => value + 1);
    } catch (reason) {
      setError(String(reason instanceof Error ? reason.message : reason));
    } finally {
      setPending('');
    }
  }

  if (!page?.items.length && !error) return null;
  return <section>
    <h3>{t("委派执行", "Delegated runs")}</h3>
    {error && <p role="alert">{error} <button className="button subtle" onClick={() => setRevision(value => value + 1)}>{t("刷新", "Refresh")}</button></p>}
    {page?.items.map(run => {
      const previousPath = project.paths.find(path => pathKey(path) === pathKey(run.project_path));
      const retryPath = previousPath || project.primary_path || '';
      const showDirectories = project.paths.length > 1 || !previousPath;
      return <details key={run.id} className="handoff-excerpts">
        <summary>{toolLabel(run.target)} · {run.cancel_requested && activeRun(run.status) ? t("正在取消", "Cancelling") : runLabels[run.status]} · {date(run.created_at)}</summary>
        <p>{t("执行 ID", "Run ID")} <code>{run.id}</code></p>
        <p>{t("工作目录", "Working directory")} <code>{run.project_path}</code></p>
        {run.retry_of && <p>{t("重试自", "Retry of")} <code>{run.retry_of}</code></p>}
        {run.snapshot_id && <p>{t("快照", "Snapshot")} <code>{run.snapshot_id}</code></p>}
        {run.error && <p>{run.error}</p>}
        {run.result && <>
          <p className="handoff-summary">{run.result.answer}</p>
          {run.result.truncated && <p className="muted">{t("结果已截断。", "Result truncated.")}</p>}
          {run.result.snapshot_current !== true && <p className="muted">{t("请用当前工作区核对结果。", "Verify against your current workspace.")}</p>}
        </>}
        {activeRun(run.status) && !run.cancel_requested &&
          <button className="button subtle" disabled={!!pending} onClick={() => void change(run.id, 'cancel')}>{t("取消执行", "Cancel run")}</button>}
        {page.can_retry && !activeRun(run.status) && run.status !== 'succeeded' &&
          <form onSubmit={event => {
            event.preventDefault();
            const root = new FormData(event.currentTarget).get('root');
            const target = typeof root === 'string' ? root : retryPath;
            if (target) void change(run.id, 'retry', target);
          }}>
            {showDirectories && <label>{t("重试工作目录", "Retry directory")}
              <select name="root" defaultValue={retryPath} disabled={!!pending || !project.paths.length}>
                {!project.paths.length && <option value="">{t("请先在项目设置中添加目录", "Add a folder in project settings first")}</option>}
                {project.paths.map(path => <option key={path} value={path}>{path}</option>)}
              </select>
            </label>}
            <button className="button subtle" disabled={!!pending || !retryPath}>{t("重试", "Retry")}</button>
          </form>}
      </details>;
    })}
  </section>;
}

function HandoffReader({project, handoffId, revision, changed, agentWritesEnabled}:
  {project: Project; handoffId: string; revision: number; changed: () => void; agentWritesEnabled: boolean}) {
  const projectId = project.id;
  const [detail, setDetail] = useState<HandoffDetail | null>(null);
  const [error, setError] = useState('');
  const [copyState, setCopyState] = useState<{state: 'copied' | 'manual'; text: string} | null>(null);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');

  useEffect(() => {
    let active = true;
    let fetching = false;
    const refresh = async () => {
      if (fetching || document.hidden) return;
      fetching = true;
      try {
        const result = await api<HandoffDetail>('handoffs?' + params({project_id: projectId, handoff_id: handoffId}));
        if (active) {setDetail(result); setError('');}
      } catch (reason) {
        if (active) setError(String(reason instanceof Error ? reason.message : reason));
      } finally {
        fetching = false;
      }
    };
    const schedule = () => void refresh();
    schedule();
    const timer = setInterval(schedule, handoffRefreshMs);
    window.addEventListener('focus', schedule);
    return () => {active = false; clearInterval(timer); window.removeEventListener('focus', schedule);};
  }, [projectId, handoffId, revision]);

  if (error) return <p role="alert">{error}</p>;
  if (!detail) return <p role="status" className="muted">{t("正在读取交接记录…", "Loading handoff…")}</p>;
  const target = toolLabel(detail.to_tool);
  const next = detail.status === 'open' ? 'accepted' : detail.status === 'accepted' ? 'done' : null;
  const instruction = [
    t(`请在当前项目通过 Memory Hub 接手交接 ${detail.id}。`, `Use Memory Hub to take over handoff ${detail.id} in this project.`),
    t(`先用 resolve_project 核对工作目录与项目 ${projectId}，再用 get_handoff 读取该 ID 的当前状态和接收方。`, `Verify the working directory and project ${projectId} using resolve_project, then check the status and recipient with get_handoff.`),
    t(`确认接收方是 ${target}，在用户授权范围内接手。开始接手时将 open 更新为 accepted，完成约定事项并说明结果后将 accepted 更新为 done。`, `Confirm the recipient is ${target} and stay within the authorized scope. Set open to accepted when starting, then accepted to done after completing the work and reporting results.`),
    t("调用 update_handoff_status 时传入 project_id 与刚读到的 expected_status。遇到冲突先重新读取。已经完成的交接只报告当前状态。", "Call update_handoff_status with project_id and the expected_status you just read. On conflict read again. Only report status for completed handoffs."),
    t("如果工具不可用或状态写入失败，告诉用户实际进展，并请用户在交接详情中手动标记。", "If the tool is unavailable or the update fails, report progress and ask the user to set status manually in handoff details."),
  ].join('\n');
  const summary = [
    `${t('项目：', 'Project: ')}${project.name}`, ...project.paths.map(path => `${t('工作目录：', 'Directory: ')}${path}`), `${t('交接：', 'Handoff: ')}${detail.title}`,
    `${t('接收方：', 'Recipient: ')}${target}`, `${t('交接 ID：', 'Handoff ID: ')}${detail.id}`, `${t('当前状态：', 'Current status: ')}${statusLabels[detail.status]}`,
    ...(detail.summary ? [`\n${t('摘要', 'Summary')}\n${detail.summary}`] : []),
    ...(detail.next_steps.length ? [t("\n下一步", "\nNext steps"), ...detail.next_steps] : []),
    ...(detail.files.length ? [t("\n相关文件", "\nRelated files"), ...detail.files] : []),
    t("请先核对项目、最新状态和当前用户授权。实际接手后，调用 update_handoff_status 将 open 更新为 accepted。", "Verify the project, latest status and current authorization. Once accepted, use update_handoff_status to change open to accepted."),
    t("如果状态写入失败，告诉用户实际进展，并请用户在交接详情中手动标记。", "If updating fails, report progress and ask the user to set status manually in handoff details."),
  ].join('\n');

  const copy = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopyState({state: 'copied', text});
    } catch {
      setCopyState({state: 'manual', text});
    }
  };

  const changeStatus = async () => {
    if (!next || saving) return;
    setSaving(true);
    setNotice('');
    try {
      const result = await api<HandoffStatusResult>('handoffs', {operation: 'status', project_id: projectId,
        handoff_id: handoffId, status: next, expected_status: detail.status});
      setDetail(current => current && {...current, status: result.status, updated_at: result.updated_at});
      setNotice(result.conflict ? t(`状态已更新为${statusLabels[result.status]}，请核对后继续。`, `Status changed to ${statusLabels[result.status]}. Check before proceeding.`) : t(`已标记为${statusLabels[result.status]}。`, `Marked as ${statusLabels[result.status]}.`));
      changed();
    } catch (reason) {
      setNotice(String(reason instanceof Error ? reason.message : reason));
    } finally {
      setSaving(false);
    }
  };

  return <article className="handoff-detail">
    <div className="handoff-detail-header">
      <div>
        <h2>{detail.title}</h2>
        <div className="handoff-route">
          <AgentIcon tool={detail.from_tool} label={toolLabel(detail.from_tool)} size={15}/>
          <span>{toolLabel(detail.from_tool)}</span>
          <Icon name="arrow"/>
          <AgentIcon tool={detail.to_tool} label={sessionToolLabels[detail.to_tool] || detail.to_tool} size={15}/>
          <span>{sessionToolLabels[detail.to_tool] || t("接收方未知", "Unknown recipient")}</span>
          <span className="meta-sep" aria-hidden="true">·</span>
          <span className={'status-chip ' + detail.status}><span className={'v4-dot ' + detail.status} aria-hidden="true"/>{statusLabels[detail.status]}</span>
        </div>
      </div>
      <div className="handoff-actions">
        <button className="button primary" onClick={() => void copy(instruction)}>{t("复制给", "Copy instructions for ")} {target} {t("的指令", " ")}</button>
        {detail.to_tool === 'claude' && <button className="button subtle" onClick={() => void copy(summary)}>{t("复制交接正文", "Copy handoff")}</button>}
        {next && <button className={next === 'accepted' && agentWritesEnabled ? 'button subtle' : 'button'}
          disabled={saving} onClick={() => void changeStatus()}>
          {next === 'accepted' ? t("手动标记为已接手", "Mark accepted") : t("标记为已完成", "Mark completed")}
        </button>}
      </div>
    </div>
    {notice && <p role="status">{notice}</p>}
    {copyState?.state === 'copied' && <p role="status">{t("已复制，可粘贴到", "Copied. Paste into ")} {target}。</p>}
    {copyState?.state === 'manual' && <div className="handoff-manual-copy">
      <p role="status">{t("请选择并复制下方指令。", "Select and copy the instructions below.")}</p>
      <textarea aria-label={t(`给 ${target} 的指令`, `Instructions for ${target}`)} value={copyState.text} readOnly rows={5}
        onFocus={event => event.currentTarget.select()}/>
    </div>}
    {detail.summary && <section><h3>{t("摘要", "Summary")}</h3><p className="handoff-summary">{detail.summary}</p></section>}
    {!!detail.next_steps.length && <section><h3>{t("下一步", "Next steps")}</h3><ol>{detail.next_steps.map((step, index) =>
      <li key={index}>{step}</li>)}</ol></section>}
    {!!detail.files.length && <section><h3>{t("相关文件", "Related files")}</h3><ul>{detail.files.map((file, index) =>
      <li key={index}><code>{file}</code></li>)}</ul></section>}
    {!!detail.topic_excerpts.length && <details className="handoff-excerpts">
      <summary>{t("关联主题摘录", "Linked topic excerpts")}</summary>
      {detail.topic_excerpts.map(excerpt => <blockquote key={excerpt.id}>
        <p>{excerpt.text}</p><small>{date(excerpt.timestamp)} · <code>{excerpt.id}</code></small>
      </blockquote>)}
    </details>}
    <dl className="handoff-metadata">
      <dt>{t("交接 ID", "Handoff ID")}</dt><dd><code>{detail.id}</code></dd>
      {detail.source_session_id && <><dt>{t("来源会话", "Source chat")}</dt><dd><code>{detail.source_session_id}</code></dd></>}
      <dt>{t("创建时间", "Created")}</dt><dd>{date(detail.created_at)}</dd>
      <dt>{t("更新时间", "Updated")}</dt><dd>{date(detail.updated_at)}</dd>
    </dl>
    <HandoffRuns project={project} handoffId={handoffId}/>
  </article>;
}

export function ProjectHandoffs({project, resume, busy, agentWritesEnabled}: {
  project: Project; resume: () => void; busy: boolean; agentWritesEnabled: boolean;
}) {
  const [status, setStatus] = useState('');
  const [pageCount, setPageCount] = useState(1);
  const [page, setPage] = useState<HandoffPage | null>(null);
  const [selected, setSelected] = useState('');
  const [creating, setCreating] = useState(false);
  const [rename, setRename] = useState<Handoff | null>(null);
  const [removing, setRemoving] = useState(false);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState('');
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!project.enabled) return;
    let active = true;
    let fetching = false;
    const refresh = async (interactive: boolean) => {
      if (fetching || (!interactive && document.hidden)) return;
      fetching = true;
      if (interactive) setLoading(true);
      try {
        let cursor = '';
        const items: HandoffPage['items'] = [];
        for (let index = 0; index < pageCount; index += 1) {
          const result: HandoffPage = await api<HandoffPage>('handoffs?' + params({project_id: project.id, status, cursor}));
          if (!active) return;
          items.push(...result.items);
          cursor = result.next_cursor || '';
          if (!cursor) break;
        }
        setPage({items, next_cursor: cursor || null});
        setError('');
      } catch (reason) {
        if (active) setError(String(reason instanceof Error ? reason.message : reason));
      } finally {
        fetching = false;
        if (active && interactive) setLoading(false);
      }
    };
    const schedule = () => void refresh(false);
    void refresh(true);
    const timer = setInterval(schedule, handoffRefreshMs);
    window.addEventListener('focus', schedule);
    return () => {active = false; clearInterval(timer); window.removeEventListener('focus', schedule);};
  }, [project.id, project.enabled, status, pageCount, revision]);

  const refresh = () => setRevision(value => value + 1);
  const remove = async (item: Handoff) => {
    if (removing || !window.confirm(t(`移除「${item.title}」？交接将从列表和 AI 查询中隐藏。`, `Remove “${item.title}”? This hides the handoff from the list and agent queries.`))) return;
    setRemoving(true);
    setError('');
    try {
      await api('handoffs', {operation: 'remove', project_id: project.id, handoff_id: item.id});
      setSelected(current => current === item.id ? '' : current);
      setPage(current => current && {...current, items: current.items.filter(row => row.id !== item.id)});
      refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setRemoving(false);
    }
  };
  const create = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (saving) return;
    const fields = new FormData(event.currentTarget);
    const text = (name: string) => String(fields.get(name) || '').trim();
    const lines = (name: string) => text(name).split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    setSaving(true);
    setFormError('');
    try {
      const result = await api<{id: string}>('handoffs', {operation: 'create', project_id: project.id,
        title: text('title'), summary: text('summary'), next_steps: lines('steps'), files: lines('files'),
        from_tool: text('from') || null, to_tool: text('to'), source_session_id: text('source') || null});
      setCreating(false);
      setStatus('');
      setPageCount(1);
      setSelected(result.id);
      refresh();
    } catch (reason) {
      setFormError(String(reason instanceof Error ? reason.message : reason));
    } finally {
      setSaving(false);
    }
  };

  if (!project.enabled) return <div className="empty-panel"><h2>{t("项目已暂停", "Project paused")}</h2>
    <button className="button" disabled={busy} onClick={resume}>{t("恢复项目", "Resume project")}</button></div>;
  return <section className="handoffs-page">
    {rename && <RenameDialog label={t("交接标题", "Handoff title")} initial={rename.title} close={() => setRename(null)}
      save={async title => {
        await api('handoffs', {operation: 'rename', project_id: project.id, handoff_id: rename.id, title});
        refresh();
      }}/>}
    <div className="handoff-list">
      <div className="handoff-list-controls">
        <select aria-label={t("按交接状态筛选", "Filter handoffs")} value={status} onChange={event => {
          setStatus(event.target.value); setPageCount(1); setSelected(''); setPage(null);
        }}>
          <option value="">{t("全部状态", "All statuses")}</option>
          {Object.entries(statusLabels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
        </select>
        <button className="text-button" disabled={loading} onClick={refresh}>{t("刷新", "Refresh")}</button>
        <button className="button" onClick={() => {setCreating(true); setFormError('');}}>{t("新建交接", "New handoff")}</button>
      </div>
      {error && <p role="alert">{error}</p>}
      {loading && !page && <p role="status" className="muted">{t("正在读取交接列表…", "Loading handoffs…")}</p>}
      {!loading && page?.items.length === 0 && <div className="handoff-list-empty"><Icon name="inbox"/><p className="muted">{t("当前没有交接记录。", "No handoffs yet.")}</p></div>}
      {page?.items.map(item => <RowActions key={item.id} label={`${t('交接操作 · ', 'Handoff actions · ')}${item.title}`} actions={[
        {label: t("重命名", "Rename"), disabled: removing, run: () => setRename(item)},
        {label: t("移除", "Remove"), danger: true, disabled: removing, run: () => void remove(item)},
      ]}>
        <button className={'session-card handoff-card' + (item.id === selected ? ' selected' : '')}
          aria-pressed={!creating && item.id === selected} onClick={() => {setCreating(false); setSelected(item.id);}}>
          <span className="handoff-card-top">
            <AgentIcon tool={item.from_tool} label={toolLabel(item.from_tool)} size={14}/>
            <Icon name="arrow"/>
            <AgentIcon tool={item.to_tool} label={toolLabel(item.to_tool)} size={14}/>
            <span className={'v4-dot ' + item.status} aria-hidden="true"/>
          </span>
          <strong>{item.title}</strong>
          <small>{direction(item.from_tool, item.to_tool)} · {statusLabels[item.status]} · {date(item.updated_at)}</small>
        </button>
      </RowActions>)}
      {page?.next_cursor && <button className="load-more" disabled={loading} onClick={() =>
        setPageCount(count => count + 1)}>{t("更多交接", "More handoffs")}</button>}
    </div>
    {creating ? <form className="handoff-detail handoff-form" onSubmit={event => void create(event)}>
      <h2>{t("新建交接", "New handoff")}</h2>
      <label>{t("标题", "Title")}<input name="title" required maxLength={200}/></label>
      <label>{t("来源", "Source")}<select name="from" aria-label={t("来源", "Source")}><option value="">{t("来源未知或由会话确定", "Unknown or inferred from chat")}</option>
        {Object.entries(sessionToolLabels).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
      </select></label>
      <label>{t("来源会话 ID", "Source chat ID")}<input name="source" placeholder={t("可选，填写本项目的会话 ID", "Optional chat ID from this project")}/></label>
      <label>{t("接收方", "Recipient")}<select name="to" aria-label={t("接收方", "Recipient")} required defaultValue=""><option value="" disabled>{t("选择接收方", "Choose recipient")}</option>
        {Object.entries(sessionToolLabels).map(([id, label]) => <option value={id} key={id}>{label}</option>)}
      </select></label>
      <label>{t("摘要", "Summary")}<textarea name="summary" rows={4} maxLength={8000}/></label>
      <label>{t("下一步", "Next steps")}<textarea name="steps" rows={3} placeholder={t("每行一项", "One per line")}/></label>
      <label>{t("相关文件", "Related files")}<textarea name="files" rows={3} placeholder={t("每行一个路径", "One path per line")}/></label>
      {formError && <p role="alert">{formError}</p>}
      <div className="handoff-actions">
        <button className="button primary" disabled={saving}>{t("保存交接", "Save handoff")}</button>
        <button className="button subtle" type="button" disabled={saving} onClick={() => setCreating(false)}>{t("取消", "Cancel")}</button>
      </div>
    </form> : selected ? <HandoffReader key={selected} project={project} handoffId={selected} revision={revision}
      changed={refresh} agentWritesEnabled={agentWritesEnabled}/> :
      <div className="handoff-detail handoff-empty-detail"><Icon name="inbox"/><h3>{t("选择一条交接查看详情", "Select a handoff")}</h3><p className="muted">{t("跨工具委派或交接上下文时，记录会出现在左侧列表中。", "Cross-tool tasks and handoffs appear on the left.")}</p></div>}
  </section>;
}
