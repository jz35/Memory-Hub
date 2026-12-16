import {t} from '../translate';
import type {AgentRun, AgentRunPage, CollaborationPage, CollaborationState, CollaborationDetail, EventPage, EvidencePage, TaskSpec} from './types';

export let csrf = '';

export function setCsrf(value: string) {
  csrf = value;
}

export async function api<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch('/api/ui/' + path, {credentials: 'same-origin', signal,
    method: body === undefined ? 'GET' : 'POST',
    headers: body === undefined ? {} : {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: body === undefined ? undefined : JSON.stringify(body)});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `请求失败 (${response.status})`);
  return result;
}

export const params = (values: Record<string, string | number>) => new URLSearchParams(Object.entries(values).map(([key, value]) => [key, String(value)])).toString();

export const date = (value: string) => value && !Number.isNaN(new Date(value).getTime()) ? new Date(value).toLocaleString(document.documentElement.lang, {hour12: false}) : t('时间未知', 'Unknown time');


export const getAgentRuns = (projectId: string, handoffId: string) =>
  api<AgentRunPage>('agent-runs?' + params({project_id: projectId, handoff_id: handoffId}));

export const changeAgentRun = (projectId: string, runId: string, operation: 'cancel' | 'retry',
  requestId?: string, projectPath?: string) =>
  api<AgentRun>('agent-runs', {project_id: projectId, run_id: runId, operation,
    ...(requestId ? {request_id: requestId} : {}),
    ...(projectPath ? {project_path: projectPath} : {})});

const readCollaboration = <T>(name: string, fields: Record<string,string|number>, signal: AbortSignal) =>
  api<T>('collaboration-' + name + '?' + params(fields), undefined, signal);

export function listCollaborationTasks(projectId:string, view:string, query:string, cursor:string|null, signal:AbortSignal) {
  return readCollaboration<CollaborationPage>('tasks', {
    project_id:projectId, view, query, ...(cursor ? {cursor} : {}),
  }, signal);
}

export const getCollaborationTask = (project_id:string, task_id:string, signal:AbortSignal) =>
  readCollaboration<CollaborationDetail>('task', {project_id,task_id}, signal);

export const getCollaborationRevision = (project_id:string, task_id:string, revision:number, signal:AbortSignal) =>
  readCollaboration<{spec:TaskSpec}>('task', {project_id,task_id,revision}, signal);

export const readCollaborationEvents = (project_id:string, task_id:string, after_seq:number, signal:AbortSignal) =>
  readCollaboration<EventPage>('events', {project_id,task_id,after_seq,limit:100}, signal);

export function readCollaborationEvidence(project_id:string, task_id:string, evidence_id:string,
  cursor:string|null, signal:AbortSignal) {
  return readCollaboration<EvidencePage>('evidence', {project_id,task_id,evidence_id,...(cursor ? {cursor} : {})}, signal);
}

export function changeCollaborationTask(project_id:string,task_id:string,expected_version:number,
  operation:'approve'|'reject'|'cancel'|'retry_review') {
  return api<CollaborationState>('collaboration', {project_id,task_id,expected_version,operation});
}

export async function downloadCollaborationPatch(project_id:string,task_id:string) {
  const response = await fetch('/api/ui/collaboration', {
    method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
    body:JSON.stringify({project_id,task_id,operation:'patch'}),
  });
  if (!response.ok) throw new Error('无法读取补丁，请刷新任务。');
  const link = document.createElement('a');
  link.href = URL.createObjectURL(await response.blob());
  link.download = 'changes.patch';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
