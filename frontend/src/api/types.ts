export type CursorCandidate = {path: string; label: string; exists: boolean};
export const sessionToolLabels: Record<string, string> = {codex: 'Codex', cursor: 'Cursor', claude: 'Claude Code', antigravity: 'Antigravity'};
export type BuiltInAgent = 'codex' | 'cursor' | 'claude' | 'antigravity';
export type AutoOnboardingResult = {project_id: string; sources: {
  tool: BuiltInAgent;
  status: 'enabled' | 'paused' | 'not_found' | 'needs_confirmation' | 'failed';
  source_path?: string;
  discovery_id?: string;
  has_messages?: boolean;
  message?: string;
}[]};
export type AutoOnboardingState = {pending: boolean; error: string; sources: AutoOnboardingResult['sources']};
export type ProjectSourceCandidate = {
  tool: 'codex' | 'cursor' | 'claude';
  workspace_path: string | null;
  source_path: string;
  match: 'configured' | 'exact' | 'parent' | 'child' | 'unknown' | 'ambiguous';
  exists: boolean;
  claimed_by: {id: string; name: string} | null;
  claim_reason?: 'registered' | 'workspace' | null;
  selectable: boolean;
  preselected: boolean;
  matched_workspaces?: {path: string; match: 'exact' | 'parent' | 'child'}[];
  preview_limited?: boolean;
};
export type ProjectSourcePreview = {project_path: string; sources: ProjectSourceCandidate[]};
export type ProjectSourceResult = Pick<ProjectSourceCandidate, 'tool' | 'source_path'> & (
  {status: 'enabled'; discovery_id: string; has_messages: boolean}
  | {status: 'failed'; error: string}
);
export type ProjectDiscoveryResult = {project_id: string; created: boolean; sources: ProjectSourceResult[]};
export type Project = {id: string; name: string; enabled: number; archived: boolean; pinned: boolean; pin_version: number; paths: string[]; primary_path: string | null; devices: string[]; messages: number; conversations: number; turns: number; content_version?: string; cursor_candidates: CursorCandidate[]};
export type Discovery = {id: string; project_id: string; tool: string; name?: string; root: string; enabled: number; counts: Record<string, number>; has_messages: boolean};
export type Installation = {journal_id: string; project_id: string | null; tool: string; status: string; root: string};
export type AutoProject = {project_id: string; name: string; path: string; created: number; enabled: number};
export type SourceDiagnostic = {
  source_id: string;
  status: string;
  detail: string;
  updated_at: string;
  tool?: string;
  path?: string;
  project_ids?: string[];
  code?: string;
  skipped_count?: number;
  skipped_offsets?: number[];
  uncertain_count?: number;
};
export type AppearanceTheme = 'light' | 'dark' | 'system';
export type HookMode = 'basic' | 'auto' | 'strict';
export type HookActivity = {
  project_id: string;
  tool: string;
  event: string;
  mode: HookMode;
  native_session_id: string;
  last_context_digest: string;
  status: string;
  detail: string;
  updated_at: string;
};
export type HookStatusSummary = {
  activity: HookActivity[];
  active_tasks: Record<string, number>;
  latest_checkpoints: Record<string, {automatic?: string; semantic?: string}>;
};
export type DeviceSource = {tool: string; path: string; enabled: boolean; project_id: string | null};
export type UnassignedSource = {source_id: string; count: number};
export type CapabilityKey = 'capture' | 'recall' | 'handoff' | 'execute' | 'review';
export type CapabilityStateView = {
  supported: boolean;
  available: boolean;
  authorized: boolean;
  effective: boolean;
  reason: string;
};
export type AgentCapabilityRow = {
  agent_id: string;
  display_name: string;
  experimental: boolean;
  capabilities: Record<CapabilityKey, CapabilityStateView>;
};
export type HubState = {collaboration: Record<string, CollaborationCapability>; projects: Project[]; device_names: Record<string, string>; messages: number; sources: SourceDiagnostic[]; discovery: Discovery[]; agent_labels: Record<string, string>; integrations: Installation[]; defaults: {codex_root: string; cursor_root: string; claude_root: string; antigravity_root?: string}; auto: {roots: string[]; include_history: boolean; projects: AutoProject[]}; last_mcp_call?: {time: string; method: string}; allow_agent_handoff_writes: boolean; ui_theme: AppearanceTheme; hook_mode?: HookMode; hooks?: HookStatusSummary; device_sources?: DeviceSource[]; unassigned?: UnassignedSource[]; agent_capabilities?: Record<string, AgentCapabilityRow[]>};
export type Conversation = {
  id: string;
  archived: boolean;
  pinned: boolean;
  parent_id: string | null;
  tool: string;
  kind: 'main' | 'subagent' | 'guardian';
  messages: number;
  turns: number;
  subagent_count: number;
  topic_ids: string[];
  topic_labels: {id: string; name: string}[];
  preview: string;
  latest_at: string;
  device_id: string;
  is_remote: boolean;
  can_rename: boolean;
};
export type ArchiveFilter = 'active' | 'archived' | 'all';
export type ConversationPage = {items: Conversation[]; next_offset: number | null; snapshot: number; archive_version: number; pin_version: number; archive_changed?: boolean; pin_changed?: boolean};
export type Message = {id: string; role: string; text: string; timestamp: string; event_at?: string; time_basis?: string; source: string; session_id: string; device_id: string; is_remote: boolean; evidence: Record<string, unknown>; text_offset?: number};
export type Topic = {
  id: string;
  name: string;
  state: 'confirmed' | 'provisional';
  session_count: number;
  first_at: string | null;
  last_at: string | null;
  representative_question: string | null;
};
export type TopicPage = {items: Topic[]; next_cursor: string | null};
export type Overview = {
  daily_conversations: {day: string; session_count: number}[];
  active_topics: {id: string; name: string; session_count: number; last_at: string}[];
  candidate_count: number;
  recent_conversations: Conversation[];
};
export type HandoffStatus = 'open' | 'accepted' | 'done';
export type HandoffStatusResult = {id: string; status: HandoffStatus; updated_at: string; conflict?: boolean};
export type Handoff = {
  id: string;
  project_id: string;
  topic_id: string | null;
  from_tool: string;
  to_tool: string;
  title: string;
  status: HandoffStatus;
  source_session_id: string | null;
  created_at: string;
  updated_at: string;
};
export type HandoffDetail = Handoff & {
  summary: string;
  next_steps: string[];
  files: string[];
  topic_excerpts: {id: string; session_id: string; role: string; timestamp: string; text: string}[];
};
export type HandoffPage = {items: Handoff[]; next_cursor: string | null};
export type Preview = {id: string; root: string; files: {path: string; content: string; changed: boolean}[]; note: string};
export type Api = <T>(path: string, body?: unknown) => Promise<T>;
export type AgentRunStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'timed_out' | 'cancelled' | 'interrupted';

export type AgentRun = {
  id: string;
  project_path: string;
  retry_of: string | null;
  target: string;
  status: AgentRunStatus;
  cancel_requested: boolean;
  created_at: string;
  snapshot_id: string | null;
  result: {answer: string; truncated: boolean; snapshot_current: boolean | null} | null;
  error: string | null;
};

export type AgentRunPage = {items: AgentRun[]; can_retry: boolean};

export type CollaborationCapability = {status: 'disabled' | 'ready' | 'blocked'; reason: string};
export type CollaborationState = {
  id: string; revision: number; state_version: number;
  state: 'proposed' | 'authorized' | 'active' | 'completed' | 'failed' | 'cancelled';
  execution_state: string; review_state: string; integration_state: string; readonly: number;
  wait_reason: string | null; waiting_since: string | null; execution_seconds: number;
  created_at: string; updated_at: string; rework_count: number;
};
export type CollaborationRow = CollaborationState & {goal: string; lead: string; runner: string; rework_limit?: number | null};
export type CollaborationPage = {items: CollaborationRow[]; next_cursor: string | null};
export type TaskSpec = {
  goal: string; acceptance: string; worker_runner: string; policy_revision: number;
  lead_ref: {lead_tool: string}; allowed_paths: string[]; allowed_commands: string[];
  selected_untracked: string[]; history_evidence_refs: string[]; rework_limit: number | null; readonly: boolean;
};
export type CollaborationDetail = CollaborationState & {
  project_id: string; spec: TaskSpec; last_seq: number; resume_summary: string;
  attempt_id: string | null;
  integration_id: string | null; code_digest: string | null; evidence_refs: Record<string, string>;
  policy: {root: string | null; model: string | null; rules_digest: string | null;
    rework_limit: number | null; checks: Record<string, string>};
  sessions: {role:'lead'|'worker'; tool:string; native_id:string; session_id:string|null}[];
};
export type CollaborationEvent = {
  task_id:string; seq:number; revision:number; attempt_id:string|null; kind:string;
  source:string; source_key:string; source_seq:number|null; created_at:string; gap:number;
  evidence_id:string|null; source_message_id:string|null; payload:Record<string, unknown>;
};
export type EventPage = {items:CollaborationEvent[]; next_seq:number; has_more:boolean};
export type EvidencePage = {id:string; kind:string; text:string; next_cursor:string|null;
  truncated:number; cleared:number; original_bytes:number; chars:number};
