import {t} from '../../i18n';
import {useState} from 'react';
import {api} from '../../api/client';

type Props = {
  projectId: string;
  projectPath?: string | null;
  disabled: boolean;
  changed: () => void | Promise<void>;
};

type SourcePreview = {
  name: string;
  root: string;
  routing: 'cwd' | 'dedicated_root';
  sampled_files: number;
  matched_messages: number;
  can_enable: boolean;
  preview_token: string;
};

const configLimit = 32 * 1024;

function sourcePrompt(projectPath: string) {
  const schema = JSON.stringify({
    version: 1, name: t('<Agent 的显示名称>', '<Agent display name>'), project_path: projectPath,
    source: {format: 'jsonl', root: t('<日志绝对目录>', '<Absolute log folder>'), routing: 'cwd'},
    fields: {session_id: 'session_id', message_id: 'message_id', role: 'role', text: 'text', cwd: 'cwd', timestamp: 'timestamp'},
    roles: {user: 'user', assistant: 'assistant'},
  }, null, 2);
  if (document.documentElement.lang === 'en') return `Prepare a Memory Hub integration for ${projectPath}.
Within local directories I authorized, locate your own chat logs and inspect a small sample. Verify the session, role, visible text and working directory fields. Include only visible user messages and assistant replies. Exclude hidden content, reasoning, tool results and other projects. Never copy log contents into the response or modify original logs or Memory Hub data.
For JSONL with one visible message per line use dot-separated field paths. Mixed logs require a verified visible_when filter such as {"field":"visibility","equals":"public"}. If visibility is uncertain, ask me to confirm the visible record format.
For other formats, a converter may append standard JSONL to a new authorized folder. Preserve stable message IDs. Shared roots require an absolute cwd per message. Only use dedicated_root without cwd when the folder is confirmed exclusive to this project. Map message_id and timestamp only if present.
Return plain JSON matching the schema below with verified paths and fields for my review. If verification fails, explain why without guessing.
${schema}`;
  return `请为当前项目生成 Memory Hub 的 Agent 接入配置。项目目录为 ${projectPath}。
在我授权的本机目录内定位你自己的会话日志，检查少量样本。确认现有记录能区分会话、消息角色、可见正文与工作目录。
只采集明确可见的用户输入和助手回复。跳过推理、隐藏记录、工具输出和其他项目。请不要在回复中复制日志正文，也不要修改原始日志或 Memory Hub 的数据文件。
如果日志是每行一条可见消息的 JSONL，可直接填写字段路径，嵌套字段用点分隔。若日志混合公开与私有消息，使用 visible_when 记录一个可确认的可见性条件，例如 {"field":"visibility","equals":"public"}。无法可靠区分时，先与我确认可见记录的格式。
其他格式可在我授权的新目录中用转换器导出标准 JSONL。持续导出应增量追加，并保留稳定的消息 ID。
共享根目录必须为每条消息提供绝对工作目录。只有已确认仅属于本项目的目录才能将 routing 设为 dedicated_root；这时可以省略 cwd 映射。message_id 和 timestamp 只在日志提供时填入。不要猜测路径或含义；无法验证请说明原因。
请返回匹配下方结构的纯 JSON，使用实际目录和字段替换示例，不加 Markdown 围栏。配置会在 Memory Hub 里预览，再由我确认启用。
${schema}`;
}

function errorText(reason: unknown) {
  return reason instanceof Error ? reason.message : t("操作失败，请重试。", "Action failed. Try again.");
}

export function AgentSourceImport({projectId, projectPath, disabled, changed}: Props) {
  const [text, setText] = useState('');
  const [preview, setPreview] = useState<SourcePreview | null>(null);
  const [dedicated, setDedicated] = useState(false);
  const [showPrompt, setShowPrompt] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const locked = disabled || busy || !projectPath;
  const prompt = projectPath ? sourcePrompt(projectPath) : '';

  const copyPrompt = async () => {
    setError('');
    try {
      await navigator.clipboard.writeText(prompt);
      setNotice(t("接入提示词已复制。", "Setup prompt copied."));
    } catch {
      setShowPrompt(true);
      setNotice(t("请选择并手动复制接入提示词。", "Select and copy the setup prompt manually."));
    }
  };

  const importSource = async (operation: 'preview' | 'enable') => {
    setError(''); setNotice(''); setBusy(true);
    try {
      if (new TextEncoder().encode(text).length > configLimit) throw new Error(t("接入配置不能超过 32 KiB。", "Configuration cannot exceed 32 KiB."));
      let spec: unknown;
      try { spec = JSON.parse(text); } catch { throw new Error(t("接入配置必须是 JSON 对象。", "Configuration must be a JSON object.")); }
      if (typeof spec !== 'object' || spec === null || Array.isArray(spec)) throw new Error(t("接入配置必须是 JSON 对象。", "Configuration must be a JSON object."));
      if (operation === 'preview') {
        setPreview(null); setDedicated(false);
        setPreview(await api<SourcePreview>('agent-sources', {operation, project_id: projectId, spec}));
      } else if (preview?.can_enable) {
        const result = await api<{enabled: boolean}>('agent-sources', {
          operation, project_id: projectId, spec, preview_token: preview.preview_token, confirm_dedicated: dedicated,
        });
        setText(''); setPreview(null); setDedicated(false);
        setNotice(result.enabled ? t("会话来源已登记。已有日志可在来源列表中补录。", "Source registered. Import existing logs from the source list.") : t("此来源已登记且处于暂停状态。", "This source is registered and paused."));
        await changed();
      }
    } catch (reason) {
      setError(errorText(reason));
    } finally {
      setBusy(false);
    }
  };

  return <section className="settings-block agent-source-import" aria-label={t("添加 Agent", "Add agent")}>
    <h3>{t("添加 Agent", "Add agent")}</h3>
    <p>{t("把接入提示词交给要接入的 Agent，再粘贴它返回的 JSON 配置。", "Send the setup prompt to the agent and paste its JSON response here.")}</p>
    <button type="button" className="button" disabled={locked} onClick={() => void copyPrompt()}>{t("复制接入提示词", "Copy setup prompt")}</button>
    {showPrompt && <textarea aria-label={t("接入提示词", "Setup prompt")} value={prompt} readOnly rows={8} onFocus={event => event.currentTarget.select()}/>}
    <form onSubmit={event => {event.preventDefault(); if (!locked && text.trim()) void importSource('preview');}}>
      <label>{t("接入配置 JSON", "Configuration JSON")}<textarea rows={6} value={text} maxLength={configLimit} disabled={locked}
        onChange={event => {setText(event.target.value); setPreview(null); setDedicated(false); setError(''); setNotice('');}}/></label>
      <label>{t('导入 JSON 配置','Import JSON configuration')}
        <input type="file" disabled={locked} accept=".json" onChange={async e => {
          const file = e.target.files?.[0];
          e.target.value = '';
          if (!file) return;
          setPreview(null); setDedicated(false); setText(''); setNotice('');
          if (file.size > configLimit) {setError(t('文件超过 32 KiB','File exceeds 32 KiB')); return;}
          setBusy(true);
          try {setText(await file.text()); setError('');}
          catch (reason) {setError(errorText(reason));}
          finally {setBusy(false);}
        }}/>
      </label>
      <button type="submit" className="button" disabled={locked || !text.trim()}>{t("预览接入配置", "Preview configuration")}</button>
    </form>
    {preview && <div className="source-row">
      <div><strong>{preview.name}</strong><code>{preview.root}</code>
        <p>{t("已检查", "Checked")} {preview.sampled_files} {t("个文件，识别到", " files and found")} {preview.matched_messages} {t("条属于本项目的可见消息。", " visible messages for this project.")}</p>
        {!preview.can_enable && <p>{t("请核对目录、字段映射和项目归属，再预览。", "Check the folder, field mapping and project before previewing.")}</p>}
        {preview.routing === 'dedicated_root' && <label className="checkbox">
          <input type="checkbox" checked={dedicated} disabled={locked} onChange={event => setDedicated(event.target.checked)}/>
          {t("该日志目录仅属于当前项目", "This log folder belongs only to this project")}
        </label>}
      </div>
      <button type="button" className="button primary" disabled={locked || !preview.can_enable || (preview.routing === 'dedicated_root' && !dedicated)}
        onClick={() => void importSource('enable')}>{t("确认启用 Agent", "Confirm and enable agent")}</button>
    </div>}
    {notice && <p role="status">{notice}</p>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
