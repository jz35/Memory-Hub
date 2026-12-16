import {t} from '../../i18n';
import type {ReactNode} from 'react';
import type {HubState} from '../../api/types';
import {RootFolderSettings} from '../../components/FolderPicker';
import {SourceDiagnostics} from '../../components/SourceDiagnostics';

type Props = {
  hub: HubState | null;
  busy: boolean;
  previewPanel: ReactNode;
  installationRow: (installation: HubState['integrations'][number]) => ReactNode;
  run: (action: () => Promise<void>, message?: string) => Promise<void>;
  act: (body: unknown) => Promise<Record<string, unknown>>;
  loadPreview: (tool: string) => void;
};

export function GlobalSettings({hub, busy, previewPanel, installationRow, run, act, loadPreview}: Props) {
  return <section className="settings-page"><div className="section-title"><p>{t("在下列目录里打开的新工作目录会自动建成项目，并登记 Codex 与 Cursor 的会话来源。", "New workspaces under these roots become projects with Codex and Cursor sources.")}</p></div>
    <div className="settings-block"><h3>{t("自动识别项目", "Project discovery")}</h3><p>{t("Git 仓库取仓库根，否则取根目录下的第一级文件夹。识别时只读取会话的工作目录信息，范围外的会话不会被读取。新的 Cursor 工作区在一分钟内识别。", "Uses the Git root or the first folder below a configured root. Only working directory metadata is read for discovery. Out-of-scope chats are skipped. New Cursor workspaces are detected within a minute.")}</p>
      <RootFolderSettings roots={hub?.auto.roots || []} history={hub?.auto.include_history ?? false} busy={busy} save={(roots, include_history) => void run(async () => {await act({action: 'auto_settings', roots, include_history});}, roots.length ? t("已保存并完成一次扫描", "Saved and scanned") : t("自动识别已关闭", "Discovery disabled"))}/>
      {hub?.auto.projects.map(p => <div className="source-row" key={p.project_id}><span className="tool-badge">auto</span><div><strong>{p.name}</strong><code>{p.path}</code><small>{p.enabled ? `${t('自动创建于 ', 'Created automatically on ')}${new Date(p.created * 1000).toLocaleString(document.documentElement.lang, {hour12: false})}` : t("已忽略：项目暂停，不会重新创建", "Ignored: paused projects will not be recreated")}</small></div><button className="button subtle" disabled={busy} onClick={() => void run(async () => {await act({action: p.enabled ? 'pause' : 'resume', project_id: p.project_id});}, p.enabled ? t("已忽略该项目", "Project ignored") : t("已恢复该项目", "Project restored"))}>{p.enabled ? t("忽略", "Ignore") : t("恢复", "Restore")}</button></div>)}
    </div>
    <div className="settings-block">
      <h3>{t("交接权限", "Handoff permissions")}</h3>
      <label className="checkbox">
        <input type="checkbox" checked={hub?.allow_agent_handoff_writes ?? true} disabled={busy || !hub}
          onChange={event => {
            const allowed = event.target.checked;
            void run(async () => {await act({action: 'handoff_settings', allow_agent_handoff_writes: allowed});},
              allowed ? t("已允许 Agent 写入交接", "Agent handoff writes enabled") : t("已关闭 Agent 交接写入，可继续读取", "Agent handoff writes disabled. Read access remains."));
          }}/>
        {t("允许 Agent 写入交接记录", "Allow agents to write handoffs")}
      </label>
      <p>{t("此设置应用于所有项目。关闭后，Agent 仍可查看现有交接。", "Applies to every project. Agents can still read existing handoffs when disabled.")}</p>
    </div>
    <div className="settings-block"><h3>{t("全局接入", "Global integration")}</h3><p>{t("写入用户目录下的 MCP 配置和 Recall Skill，对所有项目生效。Agent 先用当前目录调用 resolve_project 找到项目，再查询记录。", "Install MCP settings and the Recall Skill in your home folder for all projects. Agents use resolve_project in the current directory before searching.")}</p>
      <div className="inline-actions">{['codex', 'cursor'].map(tool => <button key={tool} className="button" disabled={busy} onClick={() => void loadPreview(tool)}>{t("预览", "Preview")} {tool === 'codex' ? 'Codex' : 'Cursor'} {t("全局接入", "Global integration")}</button>)}</div>
      {previewPanel}
      {hub?.integrations.filter(item => item.project_id === null).map(installationRow)}
    {hub && <SourceDiagnostics sources={hub.sources} projects={hub.projects}/>}
    </div></section>;
}
