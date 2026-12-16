import {t} from '../../translate.ts';
import type {CollaborationDetail, CollaborationEvent, CollaborationRow, TaskSpec} from '../../api/types';

export const columns = ['attention', 'queued', 'running', 'review', 'integration', 'completed'] as const;
export type Status = typeof columns[number] | 'failed' | 'cancelled';
export type Filter = 'board' | 'history' | 'completed' | 'failed' | 'cancelled';
export const labels: Record<Status, string> = {
  get attention() { return t('需要你', 'Needs attention'); }, get queued() { return t('排队中', 'Queued'); }, get running() { return t('执行中', 'Running'); }, get review() { return t('审查中', 'In review'); },
  get integration() { return t('待整合', 'Integration'); }, get completed() { return t('已完成', 'Completed'); }, get failed() { return t('失败', 'Failed'); }, get cancelled() { return t('已取消', 'Cancelled'); },
};

export interface Task {
  projectId: string;
  project: string;
  id: string;
  goal: string;
  lead: string;
  worker: string;
  state: 'proposed' | 'authorized' | 'active' | 'completed' | 'failed' | 'cancelled';
  execution?: 'idle' | 'running' | 'rework' | 'finished';
  review?: 'pending' | 'approved' | 'changes_requested';
  wait?: string;
  action: string;
  elapsed: string;
  reworks: number;
  recent: boolean;
  updatedAt?: string;
  limit?: number | null;
}

export interface Evidence {
  id: string;
  title: string;
  source: string;
  text: string;
  remoteId?: string;
  revision?: number;
  kind: 'diff' | 'text' | 'test';
}

export interface TaskEvent {
  seq: number;
  time: string;
  actor: string;
  title: string;
  evidence?: Evidence;
  context?: string;
  diagnostic?: boolean;
}

export interface TaskDetailData extends Task {
  version?: number;
  sessions?: CollaborationDetail['sessions'];
  patch?: boolean;
  scopeText?: string;
  summary: string;
  revision: number;
  acceptance: string;
  paths: string[];
  checks: string[];
  events: TaskEvent[];
  results?: Evidence[];
}

export function columnFor(task: Task): Status {
  if (task.state === 'completed' || task.state === 'cancelled' || task.state === 'failed') return task.state;
  if (task.state === 'proposed' || task.wait) return 'attention';
  if (task.execution === 'running' || task.execution === 'rework') return 'running';
  if (task.review === 'pending') return 'review';
  if (task.review === 'approved') return 'integration';
  return 'queued';
}

export const taskKey = (task: Task) => JSON.stringify([task.projectId, task.id]);

export function filterTasks<T extends Task>(tasks: readonly T[], projectId: string, filter: Filter, query: string): T[] {
  const term = query.trim().toLowerCase();
  return tasks.filter(task => {
    if (projectId && task.projectId !== projectId) return false;
    const status = columnFor(task);
    const terminal = ['completed', 'failed', 'cancelled'].includes(status);
    if (filter === 'board' && terminal && !(status === 'completed' && task.recent)) return false;
    if (filter === 'history' && !terminal) return false;
    if (filter !== 'board' && filter !== 'history' && filter !== status) return false;
    return [task.goal, task.project, task.lead, task.worker, task.action, '#' + task.id]
      .some(value => value.toLowerCase().includes(term));
  });
}

const waitLabels: Record<string,string> = {
  get approval() { return t('等待授权', 'Awaiting authorization'); }, get patch_confirmation() { return t('需要核对补丁', 'Check patch'); }, get rework_limit() { return t('已达返工上限', 'Rework limit reached'); }, get execution_limit() { return t('已达执行时限', 'Execution timed out'); },
  get permission() { return t('需要权限', 'Permission needed'); }, get user_decision() { return t('等待你的决定', 'Awaiting your decision'); }, get offline() { return t('执行端离线', 'Executor offline'); }, get rules_conflict() { return t('规则冲突', 'Conflicting rules'); },
  get project_paused() { return t('项目已暂停', 'Project paused'); }, get policy_changed() { return t('项目策略已变更', 'Policy changed'); }, get execution_error() { return t('执行异常，需核对', 'Check execution error'); },
  get integration_failed() { return t('整合失败，需核验', 'Check integration failure'); }, get integrated_code_changed() { return t('整合后代码已变化', 'Code changed after integration'); }, get integration_unknown() { return t('整合状态待核验', 'Verify integration'); },
  get process_unconfirmed() { return t('进程状态待核验', 'Verify process status'); }, get preparation_failed() { return t('准备失败', 'Preparation failed'); },
  get review_unavailable() { return t('自动审查需要处理', 'Check automated review'); },
};
const eventNames: Record<string,string> = {
  get created() { return t('提交任务', 'Submitted'); }, get revised() { return t('修订需求', 'Request revised'); }, get authorized() { return t('批准执行', 'Execution approved'); }, get claimed() { return t('开始准备', 'Preparing'); }, get started() { return t('开始执行', 'Started'); },
  get runner_prepared() { return t('执行环境就绪', 'Environment ready'); }, get session_bound() { return t('关联会话', 'Chat linked'); }, get workspace_bound() { return t('关联工作区', 'Workspace linked'); },
  get assistant() { return t('可见回复', 'Visible reply'); }, get tool_call() { return t('工具调用', 'Tool call'); }, get tool_result() { return t('工具输出', 'Tool output'); }, get result() { return t('执行结果', 'Execution result'); }, get usage() { return t('用量记录', 'Usage'); },
  get finished() { return t('本轮执行结束', 'Run ended'); }, get diff_verified() { return t('已核对差异', 'Changes verified'); }, get test() { return t('验证记录', 'Verification log'); }, get diff() { return t('代码差异', 'Code changes'); }, get review() { return t('审查意见', 'Review'); },
  get feedback() { return t('反馈摘要', 'Feedback'); }, get feedback_complete() { return t('主端已确认完成', 'Completion confirmed'); }, get integration_checked() { return t('整合核验', 'Integration check'); }, get integration_planned() { return t('准备整合', 'Preparing integration'); },
  get integration_blocked() { return t('整合受阻', 'Integration blocked'); }, get patch_exported() { return t('补丁已导出', 'Patch exported'); }, get workspace_command() { return t('执行验证', 'Check executed'); }, get command() { return t('验证操作', 'Check'); },
  get workspace_cleaned() { return t('工作区已清理', 'Workspace cleaned'); }, get diagnostic() { return t('诊断记录', 'Diagnostic'); }, get cancelled() { return t('已取消', 'Cancelled'); }, get stopped() { return t('已停止', 'Stopped'); }, get notice() { return t('通知记录', 'Notification'); },
  get late_result() { return t('延迟返回', 'Late result'); }, get stop_requested() { return t('请求停止', 'Stop requested'); }, get delivery_receipt() { return t('投递回执', 'Delivery receipt'); }, get recovery_requested() { return t('请求恢复', 'Recovery requested'); },
  get waiting() { return t('等待处理', 'Waiting'); }, get wait_ended() { return t('结束等待', 'Wait ended'); }, get handoff() { return t('交接内容', 'Handoff'); }, get integration_interrupted() { return t('整合中断', 'Integration interrupted'); },
  get auto_review_started() { return t('开始 Codex 自动审查', 'Codex review started'); },
};
const agentNames = {codex:'Codex', cursor:'Cursor', claude:'Claude Code'};
function label(table:Record<string,string>, key:string) {
  return Object.hasOwn(table,key) ? table[key] : key;
}
const agentName = (name:string) => label(agentNames,name);

function actionFor(row: CollaborationRow): string {
  if (row.state === 'completed') return t('已确认完成', 'Completion confirmed');
  if (row.state === 'failed') return t('执行失败', 'Execution failed');
  if (row.state === 'cancelled') return t('已取消', 'Cancelled');
  if (row.wait_reason) return label(waitLabels,row.wait_reason);
  if (row.state === 'proposed') return t('等待你授权', 'Awaiting approval');
  if (row.execution_state === 'claimed') return t('正在准备工作区', 'Preparing workspace');
  if (row.execution_state === 'running') return t('正在执行', 'Executing');
  if (row.execution_state === 'rework') return t('等待返工执行', 'Awaiting rework');
  if (row.review_state === 'pending') return t('等待 ', 'Waiting for ') + agentName(row.lead) + t(' 审查', ' review');
  if (row.integration_state === 'applied_validated') return t('已整合，待主端确认', 'Integrated, awaiting confirmation');
  if (row.review_state === 'approved') return row.readonly ? t('只读结果待确认', 'Read-only result pending confirmation') : t('审查已通过', 'Review approved');
  return t('等待执行', 'Queued');
}

export function toTask(row: CollaborationRow, projectId:string, project:string): Task {
  const seconds = row.execution_seconds;
  const elapsed = seconds >= 60 ? Math.floor(seconds/60) + t(' 分 ', 'm ') + seconds%60 + t(' 秒', 's') : seconds + t(' 秒', 's');
  return {
    id:row.id, projectId, project, goal:row.goal, lead:agentName(row.lead), worker:agentName(row.runner),
    state:row.state, wait:row.wait_reason ?? undefined, action:actionFor(row), reworks:row.rework_count,
    elapsed:t('执行 ', 'Run time: ') + elapsed, recent:true, updatedAt:row.updated_at, limit:row.rework_limit ?? null,
    execution:row.execution_state === 'claimed' || row.execution_state === 'running' ? 'running' :
      row.execution_state === 'rework' ? 'rework' : undefined,
    review:row.review_state === 'pending' || row.review_state === 'approved' ? row.review_state : undefined,
  };
}

export function mergeEvents(existing: CollaborationEvent[], page: CollaborationEvent[], taskId:string) {
  if (existing.length && existing[0].task_id !== taskId) throw new Error(t('任务不匹配', 'Task mismatch'));
  const merged = [...existing];
  let last = merged.at(-1)?.seq ?? 0;
  for (const item of page) {
    if (item.task_id !== taskId) throw new Error(t('任务不匹配', 'Task mismatch'));
    if (item.seq <= last) continue;
    if (item.seq !== last + 1) throw new Error(t('事件序号不连续', 'Event sequence gap'));
    merged.push(item);
    last = item.seq;
  }
  return merged;
}

export function specText(spec:TaskSpec) {
  return [spec.goal, spec.acceptance, spec.readonly ? t('只读执行', 'Read only') : t('允许在授权范围内修改文件', 'Changes allowed within authorized scope'),
    t('允许访问的文件', 'Allowed files'), ...spec.allowed_paths, t('验证操作', 'Check'), ...spec.allowed_commands,
    ...spec.selected_untracked.map(path => t('包含未跟踪文件 · ', 'Included untracked file · ') + path),
    ...spec.history_evidence_refs.map(ref => t('历史证据 · ', 'Historical evidence · ') + ref),
  ].join('\n');
}

export function timelineEvent(event:CollaborationEvent, lead:string):TaskEvent {
  const p = event.payload;
  const revision = ['created','revised'].includes(event.kind);
  const byLead = revision || ['review','feedback','feedback_complete'].includes(event.kind);
  const actor = byLead ? lead : event.kind === 'authorized' ? t('本机授权', 'Local approval') :
    event.source === 'hub' ? 'Memory Hub' : agentName(String(p.runner ?? 'Worker'));
  const details = [p.reason,p.operation,p.command,p.status,p.review_state,p.integration_state,
    typeof p.exit_code === 'number' ? t('退出码 ', 'Exit code ') + p.exit_code : null,
    p.resume === true ? t('原会话继续', 'Session resumed') : null, event.gap ? t('来源事件有缺口', 'Source event gap') : null,
    p.late ? t('延迟', 'Late') : null, p.truncated ? t('已截断', 'Truncated') : null, p.redacted ? t('已脱敏', 'Redacted') : null];
  const title = label(eventNames,event.kind);
  const context = [t('需求 v', 'Request v') + event.revision, event.attempt_id && t('轮次 ', 'Attempt ') + event.attempt_id.slice(0,8),
    p.tool_call_id, event.source_seq && t('来源序号 ', 'Source sequence ') + event.source_seq].filter(Boolean).join(' · ');
  const source = [actor,context,event.source_key,p.observed_at,event.source_message_id].filter(Boolean).join(' · ');
  return {
    seq:event.seq, time:new Date(event.created_at).toLocaleString(t('zh-CN','en'),{hour12:false}), actor, context,
    diagnostic:event.kind === 'diagnostic',
    title:[title,...details].filter(Boolean).join(' · '),
    evidence:revision ? {id:'revision-'+event.revision, title:t('需求原文', 'Original request'), revision:event.revision, source, kind:'text', text:''} :
      event.evidence_id ? {id:event.evidence_id, remoteId:event.evidence_id, title:t('查看', 'View ')+title, source, text:'',
        kind:event.kind === 'diff' ? 'diff' : event.kind === 'test' ? 'test' : 'text'} : undefined,
  };
}

export function toDetail(data:CollaborationDetail, project:string, events:CollaborationEvent[]):TaskDetailData {
  const {spec,policy} = data;
  const base = toTask({...data, goal:spec.goal, lead:spec.lead_ref.lead_tool, runner:spec.worker_runner},data.project_id,project);
  const scopeText = [specText(spec),'',t('策略 v', 'Policy v')+spec.policy_revision,policy.root,policy.model,
    ...Object.entries(policy.checks).map(([name,path]) => name+' → py_compile '+path),
    t('项目规则摘要 · ', 'Project rules · ')+(policy.rules_digest ?? t('未记录', 'Not recorded')), t('历史记录未保留规则原文。', 'Rule text unavailable in historical records.'),
    data.code_digest && t('代码摘要 · ', 'Code summary · ')+data.code_digest].filter(Boolean).join('\n');
  const results: Evidence[] = [];
  if (data.attempt_id) {
    const result = events.filter(event => event.kind === 'result' && event.attempt_id === data.attempt_id).at(-1);
    if (result?.evidence_id) {
      results.push({id:result.evidence_id, remoteId:result.evidence_id, title:t('执行结果', 'Execution result'), source:base.worker,
        kind:'text', text:''});
    }
    for (const [kind,title] of [['diff',t('代码差异', 'Code changes')],['test',t('验证记录', 'Verification log')]] as const) {
      const id = data.evidence_refs[kind];
      if (id) results.push({id, remoteId:id, title, source:t('Memory Hub · 本轮执行', 'Memory Hub · Current run'), kind, text:''});
    }
  }
  return {...base, version:data.state_version, revision:data.revision, sessions:data.sessions, scopeText,
    summary:data.resume_summary, acceptance:spec.acceptance, paths:spec.allowed_paths, checks:spec.allowed_commands,
    results,
    patch:data.wait_reason === 'patch_confirmation', limit:spec.rework_limit ?? policy.rework_limit,
    events:events.map(event => timelineEvent(event,base.lead))};
}
