import {t} from '../../i18n';
import {useState, type FormEvent, type ReactNode} from 'react';
import {api} from '../../api/client';
import {sessionToolLabels, type AutoOnboardingState, type BuiltInAgent, type CursorCandidate, type HookMode, type HubState, type Installation, type Preview, type Project} from '../../api/types';
import {AgentIcon} from '../../components/AgentIcon';
import {Icon} from '../../components/Icon';
import {scanProgress} from '../../components/scanProgress';
import {SourceDiagnostics} from '../../components/SourceDiagnostics';
import {AgentSourceImport} from './AgentSourceImport';
import {CAPABILITY_KEYS, CAPABILITY_LABELS, capabilityReasonText} from './capabilities';

const builtInAgents: BuiltInAgent[] = ['codex', 'cursor', 'claude', 'antigravity'];
const detectionLabels = {
  enabled: t("发现已开启，等待新会话", "Discovery on, waiting for chats"), paused: t("发现已暂停", "Discovery paused"), not_found: t("未找到来源", "No source found"),
  needs_confirmation: t("需要确认来源", "Confirm source"), failed: t("检测失败", "Detection failed"),
};

type Props = {
  hub: HubState;
  selected: Project;
  projectId: string;
  pending: Set<string>;
  operate: (key: string, action: () => Promise<void>, message?: string) => Promise<void>;
  cursorRoot: string;
  setCursorRoot: (value: string) => void;
  cursorChoices: CursorCandidate[];
  date: (value: string) => string;
  run: (action: () => Promise<void>, message?: string) => Promise<void>;
  apiPost: (path: string, body: unknown) => Promise<unknown>;
  installationRow: (installation: Installation) => ReactNode;
  renderPreview: (plan: Preview, clear: () => void) => ReactNode;
  autoOnboarding?: AutoOnboardingState;
  retryAutoOnboarding: (tool?: BuiltInAgent) => void;
  refreshSources: () => Promise<void>;
  openTasks?: () => void;
};

export function ToolsPage({hub, selected, projectId, pending, operate, cursorRoot, setCursorRoot, cursorChoices, date, apiPost,
  installationRow, renderPreview, autoOnboarding, retryAutoOnboarding, refreshSources, openTasks}: Props) {
  const [chosenRoot, setChosenRoot] = useState('');
  const [preview, setPreview] = useState<{root: string; plan: Preview} | null>(null);
  const targetRoot = selected.paths.includes(chosenRoot) ? chosenRoot : selected.primary_path || '';
  const projectSources = hub.discovery.filter(source => source.project_id === projectId);
  const builtInSources = projectSources.filter(source => builtInAgents.some(tool => tool === source.tool));
  const customSources = projectSources.filter(source => !builtInSources.includes(source));
  const detectDisabled = !selected.enabled || !selected.paths.length || autoOnboarding?.pending;
  const loadProjectPreview = (tool: string) => void operate("preview", async () => {
    setPreview(null);
    const plan = await api<Preview>('integration', {operation: 'preview', project_id: projectId, tool, root: targetRoot});
    setPreview({root: targetRoot, plan});
  });
  const loadHookPreview = (tool: BuiltInAgent) => void operate("preview-hooks-" + tool, async () => {
    setPreview(null);
    const plan = await api<Preview>('integration', {operation: 'preview_hooks', project_id: projectId, tool, root: targetRoot});
    setPreview({root: targetRoot, plan});
  });
  const hookMode: HookMode = hub.hook_mode || 'auto';
  const hookActivity = (hub.hooks?.activity || []).filter(item => item.project_id === projectId);
  const activeTaskCount = hub.hooks?.active_tasks?.[projectId] || 0;
  const projectCheckpoints = hub.hooks?.latest_checkpoints?.[projectId];
  const agentCapabilities = hub.agent_capabilities?.[projectId] || [];
  const submit = (event: FormEvent<HTMLFormElement>, tool: string) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const root = String(form.get('root'));
    const pathKey = (path: string) => {
      const normalized = path.replaceAll('\\', '/').replace(/\/+$/, '');
      return /^[a-z]:\//i.test(normalized) || normalized.startsWith('//') ? normalized.toLowerCase() : normalized;
    };
    const registered = hub.discovery.find(item => item.project_id === projectId && item.tool === tool &&
      pathKey(item.root) === pathKey(root));
    const replacement = registered && hub.sources.some(item => item.source_id === 'discovery:' + registered.id &&
      item.code === 'directory_replaced');
    if (replacement && !window.confirm(t("来源目录已被替换。确认这是可信目录并重新登记？", "The source directory changed. Trust and register it again?"))) return;
    void operate(registered?.id || projectId + tool, async () => {
      await apiPost('discovery', {background: true, operation: 'register', project_id: projectId, tool, root,
        include_history: form.get('history') === 'on', confirm_identity: Boolean(replacement)});
    }, t("自动发现已开启", "Discovery enabled"));
  };
  return <section className="settings-page v4-tools-page">
    <div className="v4-page-header">
      <div className="section-title"><h2>{t("工具接入", "Tools")}</h2><p>{t("开启会话发现后，新会话会自动归入项目。各来源可以独立扫描和补录。", "Enable discovery to associate new chats automatically. Each source can be scanned independently.")}</p></div>
      <button type="button" className="button primary" onClick={() => {
        const area = document.querySelector<HTMLTextAreaElement>('.agent-source-import form textarea');
        area?.scrollIntoView({behavior: 'smooth', block: 'center'});
        area?.focus();
      }}><Icon name="plus"/>{t('添加 Agent','Add agent')}</button>
    </div>
    <div className="settings-block">
      <label>{t("项目接入目录", "Integration directory")}
        <select value={targetRoot} disabled={!selected.enabled || !selected.paths.length}
          onChange={event => {setChosenRoot(event.target.value); setPreview(null);}}>
          {!selected.paths.length && <option value="">{t("请先在项目设置中添加目录", "Add a folder in project settings first")}</option>}
          {selected.paths.map(path => <option key={path} value={path}>
            {path === selected.primary_path ? t("主目录 · ", "Primary · ") : ''}{path}
          </option>)}
        </select>
      </label>
      <div className="inline-actions">
        <button className="button" disabled={detectDisabled} onClick={() => retryAutoOnboarding()}>{t("重新检测 Agent", "Detect agents again")}</button>
        {autoOnboarding?.pending && <span role="status">{t("正在检测 Agent…", "Detecting agents…")}</span>}
      </div>
      {autoOnboarding?.error && <p role="alert" className="danger">{autoOnboarding.error}</p>}
    </div>
    <div className="tool-grid">
      {builtInAgents.map(tool => {
        const sourceRoot = tool === 'claude' ? hub.defaults.claude_root
          : tool === 'antigravity' ? (hub.defaults.antigravity_root || '')
          : hub.defaults.codex_root;
        const detected = autoOnboarding?.sources.find(result => result.tool === tool);
        const registered = projectSources.filter(source => source.tool === tool);
        const unavailable = registered.some(source => source.enabled && hub.sources.some(issue =>
          issue.source_id === `discovery:${source.id}` && ['directory_replaced', 'source_missing'].includes(issue.code || '')));
        const status = unavailable ? detectionLabels.needs_confirmation
          : registered.some(source => source.enabled && source.has_messages) ? t("已采集到会话", "Chats imported")
          : registered.some(source => source.enabled && source.counts.pending) ? t("正在检查日志", "Checking logs")
          : registered.some(source => source.enabled && source.counts.baseline) ? t("可补录历史", "History available")
          : registered.some(source => source.enabled) ? detectionLabels.enabled
          : registered.length ? detectionLabels.paused : detected && detectionLabels[detected.status];
        const retryable = detected && ['not_found', 'needs_confirmation', 'failed'].includes(detected.status);
        return <div className="tool-panel" key={tool}>
          <div className="tool-panel-title">
            <span className={'tool-symbol ' + tool}><AgentIcon tool={tool} label={sessionToolLabels[tool]} size={24}/></span>
            <div><h3>{sessionToolLabels[tool]}</h3><p>{tool === 'claude' ? t("本机会话采集", "Local chat capture") : tool === 'antigravity' ? t("自动采集 · MCP 召回 · Hook", "Auto-capture · MCP recall · Hooks") : t("自动采集 · 只读召回", "Auto-capture · Read-only recall")}</p></div>
          </div>
          {status && <div className="inline-actions"><span>{status}</span>
            {retryable && <button type="button" className="text-button" disabled={detectDisabled}
              onClick={() => retryAutoOnboarding(tool)}>{t("重试", "Retry")} {sessionToolLabels[tool]}</button>}
          </div>}
          {retryable && detected.message && <p className="muted">{detected.message}</p>}
          <form onSubmit={event => submit(event, tool)}>
            {tool === 'cursor' && <div className="candidate-list">
              <small>{t("会话保存在本机 .cursor/projects 里，不在项目文件夹中。选择下方目录，或自行粘贴 agent-transcripts 的完整路径。不要填写整个 projects 目录。", "Chats live under .cursor/projects. Select a folder or paste the full agent-transcripts path. Do not use the entire projects directory.")}</small>
              {cursorChoices.map(candidate => <button type="button" key={candidate.path} disabled={!candidate.exists}
                aria-pressed={cursorRoot === candidate.path} className={'candidate ' + (cursorRoot === candidate.path ? 'selected' : '')}
                onClick={() => setCursorRoot(candidate.path)}>
                <strong>{candidate.exists ? candidate.label : t("尚未创建", "Not created")}</strong><code>{candidate.path}</code>
              </button>)}
              {cursorChoices.length > 0 && !cursorChoices.some(candidate => candidate.exists) &&
                <small>{t("此项目尚无 Cursor 会话目录。请在 Cursor 中单独打开这个项目并发送一条消息，目录生成后会自动刷新。不要选择父目录或其他项目的会话。", "Open this project separately in Cursor and send a message. The list refreshes automatically. Avoid parent folders and other projects.")}</small>}
              {!cursorChoices.length && <small>{t("先为项目添加本地目录，才能定位 Cursor 会话。", "Add a local project folder to locate Cursor chats.")}</small>}
            </div>}
            <label>{t("会话来源目录", "Chat source folder")}{tool === 'cursor'
              ? <input name="root" required value={cursorRoot} onChange={event => setCursorRoot(event.target.value)} placeholder={t("agent-transcripts 的完整路径", "Full agent-transcripts path")}/>
              : <input name="root" required defaultValue={sourceRoot} placeholder={sourceRoot}/>}
            </label>
            {tool === 'claude' && <small>{t("填写本地 JSONL 日志目录。按日志中的工作目录匹配项目，采集结果保存在本机。", "Enter a local JSONL folder. Chats are matched by working directory and saved locally.")}</small>}
            {tool === 'codex' && <small>{t("只读取元数据匹配的项目会话。", "Only chats with matching metadata are read.")}</small>}
            {tool === 'cursor' && <small>{t("点选上面的目录后即可开启发现。", "Select a folder above to enable discovery.")}</small>}
            {tool === 'antigravity' && <small>{t("填写本机 Antigravity 目录（默认 ~/.gemini/antigravity）。按 conversation_summaries.db 的工作区归属匹配当前项目。", "Enter local Antigravity folder (default ~/.gemini/antigravity). Matched to this project via conversation_summaries.db.")}</small>}
            <label className="checkbox"><input name="history" type="checkbox"/>{t("同时补录已有会话", "Import existing chats")}</label>
            <button className="button" disabled={pending.has(projectId + tool) || registered.some(r => pending.has(r.id)) || !selected.enabled || (tool === 'cursor' && !cursorRoot.trim())}>{t("开启自动发现", "Enable discovery")}</button>
          </form>
          {tool !== 'claude' && <div className="tool-panel-bottom">
            <span>{tool === 'antigravity' ? t("项目级 Recall Skill（MCP 在全局设置中配置）", "Project Recall Skill (configure MCP in Global settings)") : t("项目级 MCP + Recall Skill", "Project MCP + Recall Skill")}</span>
            <button className="text-button" disabled={pending.has("preview") || !selected.enabled || !targetRoot} onClick={() => loadProjectPreview(tool)}>{t("预览接入 →", "Preview integration →")}</button>
          </div>}
        </div>;
      })}
      {customSources.map(item => {
        const name = item.name || item.tool;
        const issue = hub.sources.find(source => source.source_id === 'discovery:' + item.id &&
          ['error', 'unavailable', 'warning', 'quarantined'].includes(source.status));
        return <div className="tool-panel custom-source" key={item.id}>
          <div className="tool-panel-title">
            <span className={'tool-symbol ' + (/^antigravity$/i.test(name) ? 'antigravity' : 'custom')}>
              <AgentIcon tool={item.tool} label={name} size={24}/>
            </span>
            <div><h3>{name}</h3><p>{t('本机会话采集', 'Local chat capture')}</p></div>
          </div>
          <div className="source-row">
            <div>
              <strong>{!item.enabled ? t('发现已暂停', 'Discovery paused') : issue ? t('来源需要检查', 'Check source')
                : item.has_messages ? t('已采集到会话', 'Chats imported') : t('等待新会话', 'Waiting for chats')}</strong>
              <label>{t('会话来源目录', 'Chat source folder')}<input readOnly value={item.root} title={item.root}/></label>
              <small>{Object.entries(item.counts).map(([key, value]) => key + ': ' + value).join(' · ')}</small>
            </div>
            <button className="button subtle" disabled={pending.has(item.id)} onClick={() => void operate(item.id, async () => {await apiPost('discovery', {background: true, operation: 'backfill', id: item.id});}, t("历史补录已安排", "Import scheduled"))}>{t("补录历史", "Import history")}</button><button className="button" disabled={pending.has(item.id)} onClick={() => void operate(item.id, async () => {await apiPost('discovery', {background: true, operation: 'toggle', id: item.id, enabled: !item.enabled});})}>{item.enabled ? t("暂停", "Pause") : t("开启", "Enable")}</button>
          </div>
        </div>;
      })}
    </div>
    {preview && preview.root === targetRoot && renderPreview(preview.plan, () => setPreview(null))}
    <AgentSourceImport key={targetRoot} projectId={projectId} projectPath={targetRoot}
      disabled={!selected.enabled || !targetRoot} changed={refreshSources}/>
    <div className="section-bar">
      <span>{t("发现来源", "Discovery sources")}</span>
      {openTasks && <button type="button" className="text-button" onClick={openTasks}>{t("前往任务列表", "View tasks")}<Icon name="chevronRight"/></button>}
    </div>
    <p className="v4-hint">{t("开启后新增会话自动进入项目。关闭发现不会删除已保存的原文。", "New chats will appear automatically. Disabling discovery keeps saved transcripts.")}</p>
    <div className="v4-list">
    {builtInSources.map(item => {
      const total = Math.max(0, Object.values(item.counts).reduce((sum, count) => sum + count, 0) - (item.counts.baseline || 0));
      const done = Math.max(0, total - (item.counts.pending || 0));
      return <div className="source-row v4-job" key={item.id}>
        <AgentIcon tool={item.tool} label={sessionToolLabels[item.tool] || item.name || item.tool} size={26}/>
        <div>
          <div className="v4-job-head">
            <span className={'tool-badge ' + item.tool}>{sessionToolLabels[item.tool] || item.name || item.tool}</span>
            <strong>{item.enabled ? (item.has_messages ? t("已采集到会话", "Chats imported") : item.counts.pending ? t("正在检查日志", "Checking logs") : item.counts.baseline ? t("可补录历史", "History available") : t("发现已开启，等待新会话", "Discovery on, waiting for chats")) : t("发现已暂停", "Discovery paused")}</strong>
          </div>
          <div className="v4-job-status">
            {item.enabled && total > 0 && item.counts.pending > 0 && <progress max={total} value={done}/>}
            <small>{scanProgress(item.counts)}</small>
          </div>
          <code>{item.root}</code>
          <small>{Object.entries(item.counts).map(([key, value]) => `${key}: ${value}`).join(' · ') || t("等待新会话", "Waiting for chats")}</small>
        </div>
        <button className="button subtle" disabled={pending.has(item.id)} onClick={() => void operate(item.id, async () => {await apiPost('discovery', {background: true, operation: 'backfill', id: item.id});}, t("历史补录已安排", "Import scheduled"))}>{t("补录历史", "Import history")}</button>
        <button className="button" disabled={pending.has(item.id)} onClick={() => void operate(item.id, async () => {await apiPost('discovery', {background: true, operation: 'toggle', id: item.id, enabled: !item.enabled});})}>{item.enabled ? t("暂停", "Pause") : t("开启", "Enable")}</button>
      </div>;
    })}
    </div>
    <div className="connection-check"><div><h3>{t("自动记忆 Hook", "Automatic memory hooks")}</h3><p>{t("在会话开始、提问和回复结束时自动加载上下文并保存检查点。", "Load context on session start/prompt and save automatic checkpoints on stop.")}</p><small>{t("活跃记忆任务：", "Active memory tasks: ")}{activeTaskCount}{projectCheckpoints?.semantic ? ` · ${t("语义检查点：", "Semantic: ")}${date(projectCheckpoints.semantic)}` : ''}{projectCheckpoints?.automatic ? ` · ${t("自动检查点：", "Automatic: ")}${date(projectCheckpoints.automatic)}` : ''}</small></div>
      <label>{t("运行模式", "Mode")}
        <select value={hookMode} disabled={pending.has('hook-mode')} onChange={event => {
          const nextMode = event.target.value as HookMode;
          void operate('hook-mode', async () => {
            await apiPost('action', {action: 'hook_settings', hook_mode: nextMode});
          }, t("Hook 模式已更新", "Hook mode updated"));
        }}>
          <option value="basic">{t("基础（仅观察）", "Basic (observe only)")}</option>
          <option value="auto">{t("自动（推荐）", "Auto (recommended)")}</option>
          <option value="strict">{t("严格（结束前提醒补保存）", "Strict (prompt once before stop)")}</option>
        </select>
      </label>
    </div>
    <div className="settings-block">
      <div className="inline-actions">
        {builtInAgents.map(tool => <button key={tool} type="button" className="button"
          disabled={pending.has('preview-hooks-' + tool) || !selected.enabled || !targetRoot}
          onClick={() => loadHookPreview(tool)}>{t("预览 ", "Preview ")}{sessionToolLabels[tool]} Hook</button>)}
      </div>
      {hookActivity.length > 0 ? hookActivity.map(item => <div className="source-row" key={`${item.tool}:${item.event}`}>
        <span className={'tool-badge ' + item.tool}>{sessionToolLabels[item.tool] || item.tool}</span>
        <div><strong>{item.event} · {item.status}</strong><small>{date(item.updated_at)}{item.detail ? ` · ${item.detail}` : ''}</small></div>
      </div>) : <small className="muted">{t("此项目尚未观察到 Hook 触发。", "No hook events observed for this project yet.")}</small>}
    </div>
    <div className="connection-check"><div><h3>{t("连接检查", "Connection check")}</h3><p>{t("配置写入、MCP 可达和 Agent 实际查询是三个不同状态。", "Configuration, MCP availability and agent queries are checked separately.")}</p><small>{hub.last_mcp_call ? `${t('服务实际收到查询：', 'Query received: ')}${date(hub.last_mcp_call.time)} · ${hub.last_mcp_call.method}${t('（不证明特定客户端身份）', ' (client identity not verified)')}` : t("尚未观察到 MCP 工具查询", "No MCP query observed")}</small></div><button className="button" disabled={pending.has("probe")} onClick={() => void operate("probe", async () => {await apiPost('integration', {operation: 'probe'});}, t("MCP 服务连接检查通过；请在实际 Agent 中验证 Recall Skill", "MCP connected. Verify the Recall Skill in your agent."))}>{t("检查 MCP 连接", "Check MCP connection")}</button></div>
    {hub.integrations.filter(item => item.project_id === projectId).map(installationRow)}
    {agentCapabilities.length > 0 && <div className="settings-block">
      <h3>{t("Agent 能力状态", "Agent capability status")}</h3>
      <p>{t("分别展示采集、查询、交接、执行与审查五项能力的实际可用状态与原因。", "Shows effective status and reasons across capture, recall, handoff, execute, and review.")}</p>
      <div className="capability-grid">
        {agentCapabilities.map(row => <div className="capability-card" key={row.agent_id}>
          <div className="inline-actions">
            <strong>{row.display_name}</strong>
            {row.experimental && <span className="tool-badge">{t("实验", "Experimental")}</span>}
          </div>
          <div className="capability-pills">
            {CAPABILITY_KEYS.map(key => {
              const st = row.capabilities[key];
              const label = t(CAPABILITY_LABELS[key].zh, CAPABILITY_LABELS[key].en);
              const reasonZh = capabilityReasonText(st.reason, 'zh');
              const reasonEn = capabilityReasonText(st.reason, 'en');
              return <span key={key} className={'capability-pill ' + (st.effective ? 'ok' : 'off')}
                title={t(reasonZh, reasonEn)}>
                <strong>{label}</strong> · {t(reasonZh, reasonEn)}
              </span>;
            })}
          </div>
        </div>)}
      </div>
    </div>}
    <SourceDiagnostics key={projectId} sources={hub.sources} projects={hub.projects} projectId={projectId}/>
  </section>;
}
