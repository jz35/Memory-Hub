import {t} from '../../i18n';
import {useLayoutEffect, useRef, useState} from 'react';
import {downloadCollaborationPatch} from '../../api/client';
import {columnFor, labels, type Evidence, type TaskDetailData} from './boardModel';
import {TaskTimeline} from './TaskTimeline';
import {EvidenceViewer} from './EvidenceViewer';
import {StatusMark} from './TaskCard';

const actions = {get approve() { return t("批准执行", "Approve execution"); }, get reject() { return t("拒绝提案", "Reject proposal"); }, get cancel() { return t("取消任务", "Cancel task"); }, get retry_review() { return t("重试自动审查", "Retry automated review"); }} as const;
export type TaskAction = keyof typeof actions;
type Props = {
  task: TaskDetailData;
  back: () => void;
  canApprove?: boolean;
  openSession?: (id:string) => Promise<void>;
  onAction: (task: TaskDetailData, action: TaskAction) => Promise<void>;
};

export function TaskDetail({task, back, onAction, openSession, canApprove = true}: Props) {
  const [selected, setSelected] = useState<{item:Evidence; returnLabel:string}>();
  const [confirmation, setConfirmation] = useState<{action:TaskAction; version?:number}>();
  const pending = confirmation?.version === task.version ? confirmation?.action : undefined;
  const [manualCopy, setManualCopy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  const viewer = useRef<HTMLDivElement>(null);
  const evidenceButton = useRef<HTMLButtonElement | null>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const status = columnFor(task);
  const choices: TaskAction[] = task.state === 'proposed' ? ['approve', 'reject'] :
    task.wait === 'review_unavailable' ? ['retry_review', 'cancel'] :
    ['active','authorized'].includes(task.state) ? ['cancel'] : [];
  const request: Evidence = {
    id: 'request', title: t("需求与执行范围", "Request and scope"), kind: 'text', source: task.lead + t(" · 需求 v", " · Request v") + task.revision,
    text: task.scopeText ?? [task.goal, task.acceptance, t("允许访问的文件", "Allowed files"), ...task.paths, t("验证操作", "Checks"), ...task.checks].join('\n\n'),
  };
  const currentEvidence = selected?.item ?? task.results?.[0] ?? request;

  function selectEvidence(item: Evidence, button: HTMLButtonElement, returnLabel: string) {
    evidenceButton.current = button;
    setSelected({item,returnLabel});
    viewer.current?.focus();
  }

  useLayoutEffect(() => {heading.current?.focus();}, []);
  useLayoutEffect(() => {if (pending) confirm.current?.focus();}, [pending]);

  useLayoutEffect(() => {
    if (!busy && confirmation && confirmation.version !== task.version) {
      setConfirmation(undefined);
      setMessage(t("任务已更新，请重新核对后再操作。", "Task updated. Review it before proceeding."));
      heading.current?.focus();
    }
  }, [busy,confirmation,task.version]);

  async function copySummary() {
    try {
      await navigator.clipboard.writeText(task.summary);
      setManualCopy(false);
      setMessage(t("已复制接续摘要", "Summary copied"));
    } catch {
      setManualCopy(true);
      setMessage(t("浏览器未允许复制，请手动复制下方摘要。", "Clipboard unavailable. Copy the summary below manually."));
    }
  }

  function dismiss() {
    setConfirmation(undefined);
    trigger.current?.focus();
  }
  async function apply(action: TaskAction) {
    setBusy(true);
    try {
      await onAction(task, action);
      setMessage(t("已更新 · ", "Updated · ") + actions[action]);
      setConfirmation(undefined);
      heading.current?.focus();
    } catch (error) {
      setConfirmation(undefined);
      setMessage(error instanceof Error ? error.message : t("操作未完成，请核对任务状态后重试。", "Action failed. Check task status and retry."));
      heading.current?.focus();
    } finally {
      setBusy(false);
    }
  }

  return <article className="cb-detail" data-status={status} onKeyDown={event => {
    if (event.key === 'Escape' && !busy) pending ? dismiss() : back();
  }}>
    <button className="cb-link" onClick={back} disabled={busy}><span aria-hidden="true">←</span>{t("返回看板", "Back to board")}</button>
    <div className="cb-summary">
      <div className="cb-event"><span>{task.project} · #{task.id} {t("· 需求 v", "· Request v")}{task.revision}</span>
        <span className="cb-state"><StatusMark status={status}/>{labels[status]}</span></div>
      <h2 ref={heading} tabIndex={-1}>{task.goal}</h2>
      <p>{task.lead} → {task.worker}　·　{task.action}　·　{task.elapsed}　{t("·　返工", "· Rework")} {task.reworks}{task.limit === null ? '' : '/' + (task.limit ?? 2)}</p>
      {task.sessions?.length === 0 && <p>{t("尚未关联来源会话，仅展示已记录的任务事件。", "No source chat linked. Showing recorded events only.")}</p>}
      {task.sessions?.map(link => <p className="cb-session" key={link.role}>
        {link.role === 'lead' ? t("主端", "Requester") : t("执行端", "Executor")} · {link.tool} <code>{link.native_id}</code>
        {link.session_id && openSession ? <button className="cb-link" onClick={() =>
          void openSession(link.session_id!).catch(() => setMessage(t("来源会话暂不可用。", "Source chat unavailable.")))}>{t("打开来源会话", "Open source chat")}</button> :
          <span>{task.execution === 'running' ? t("正在采集，尚未关联", "Importing, not linked yet") : t("未找到对应会话日志", "No matching chat log")}</span>}
      </p>)}
      <div className="cb-controls">
        {task.patch && <button className="button" onClick={() => void downloadCollaborationPatch(task.projectId,task.id)
          .catch(() => setMessage(t("无法读取补丁，请刷新任务。", "Cannot read patch. Refresh the task.")))}>{t("下载补丁", "Download patch")}</button>}
        {task.results?.map(item => <button key={item.id} className="button"
          aria-pressed={currentEvidence.id === item.id}
          onClick={event => selectEvidence(item,event.currentTarget,t("返回任务操作", "Back to task actions"))}>{item.title}</button>)}
        <button className="button" onClick={event =>
          selectEvidence(request,event.currentTarget,t("返回任务操作", "Back to task actions"))}>{t("核对执行范围", "Review scope")}</button>
        <button className="button" onClick={() => void copySummary()}>{t("复制接续摘要", "Copy handoff summary")}</button>
        {choices.map(action => <button className={'button ' + (action === 'approve' || action === 'retry_review' ? 'primary' : 'cb-danger')}
          key={action} disabled={busy || (action === 'approve' && !canApprove)} onClick={event => {
            trigger.current = event.currentTarget; setConfirmation({action,version:task.version}); setMessage('');
          }}>{actions[action]}</button>)}
      </div>
      {pending && <div className="cb-confirm">
        <p>{t("确认要对 #", "Confirm for #")}{task.id} {actions[pending]}{t("吗？", "?")}{pending === 'approve' ?
          t("请核对下方执行范围。写入任务通过审查后可更改原工作区。", "Check the scope below. Approved write tasks can modify your workspace.") : pending === 'retry_review' ?
          t("Codex 将读取本轮证据并重新审查。", "Codex will review the evidence again.") : t("取消或拒绝不会清除已有证据，也不会撤销已写入的改动。", "Cancelling or rejecting keeps existing evidence and changes.")}</p>
        {pending === 'approve' && <pre>{request.text}</pre>}
        <button ref={confirm} className="button" disabled={busy} onClick={dismiss}>{t("暂不操作", "Not now")}</button>
        <button className="button" disabled={busy || (pending === 'approve' && !canApprove)} onClick={() => void apply(pending)}>{t("确认", "Confirm ")}{actions[pending]}</button>
      </div>}
      <div role="status">{message}</div>
      {manualCopy && <textarea aria-label={t("接续摘要", "Handoff summary")} readOnly rows={3} value={task.summary}
        onFocus={event => event.target.select()}/>}
    </div>
    <div className="cb-inspect">
      <TaskTimeline events={task.events} active={currentEvidence.id}
        select={(item,button) => selectEvidence(item,button,t("返回时间线", "Back to timeline"))}/>
      <div ref={viewer} tabIndex={-1} className="cb-viewer">
        {selected && <button className="cb-link" onClick={() => evidenceButton.current?.focus()}>{selected.returnLabel}</button>}
        <EvidenceViewer key={currentEvidence.id} item={currentEvidence} projectId={task.projectId} taskId={task.id}/>
      </div>
    </div>
  </article>;
}
