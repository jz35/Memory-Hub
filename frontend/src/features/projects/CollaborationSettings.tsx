import {t} from '../../i18n';
import {useState} from 'react';
import {api, downloadCollaborationPatch} from '../../api/client';
import './collaboration.css';

type Row = {id:string; goal:string; column:string};
type Status = {mode:string;lead_id:string;auto_accept:boolean;expires_at:number;reviewer:string;runners:string[];enabled:boolean; revision:number; model:string; root:string; paths:string[]; codex_auto_review:boolean;
  checks:Record<string,string>; leads:{id:string; label:string}[]; items:Row[]; next_cursor?:string};
type Preview = Pick<Status,'model'|'root'|'paths'|'checks'> & {digest:string; rules:string[];
  attempt_seconds:number; total_seconds:number; rework_limit:number};
type Task = Row & {state:string; revision:number; state_version:number; wait_reason:string;
  integration_id:string|null; resume_summary:string; spec:{goal:string; acceptance:string;
  worker_runner:string; lead_ref:{lead_tool:string}; readonly:boolean; policy_revision:number;
  allowed_paths:string[]; allowed_commands:string[]; selected_untracked:string[]; history_evidence_refs:string[]}};
const join = (values:string[]) => values.join('、') || t("无", "None");

export function CollaborationSettings({projectId,paths}:{projectId:string;paths:string[]}) {
  const [status,setStatus] = useState<Status>();
  const [task,setTask] = useState<Task>();
  const [preview,setPreview] = useState<Preview>();
  const [root,setRoot] = useState(paths[0] || '');
  const [files,setFiles] = useState('');
  const [checks,setChecks] = useState<string[]>([]);
  const [mode,setMode] = useState('manual');
  const [lead,setLead] = useState('');
  const [expires,setExpires] = useState(0);
  const [accept,setAccept] = useState(false);
  const [runners,setRunners] = useState(['claude']);
  const [legacy,setLegacy] = useState(false);
  const [autoReview,setAutoReview] = useState(false);
  const [busy,setBusy] = useState(false);
  const [message,setMessage] = useState('');
  const [label,setLabel] = useState('');
  const [secret,setSecret] = useState('');
  const scope = {project_id:projectId};
  const post = <T,>(operation:string,fields:object={}) => api<T>('collaboration',{...scope,operation,...fields});
  const names = [...new Set(files.split('\n').map(s=>s.trim()).filter(Boolean))];
  const policy = {mode,lead_id:lead,expires_at:mode==='manual'?0:expires,
    auto_accept:mode==='autonomous' && accept,runners,root,paths:names,checks,reviewer:autoReview?'codex':'',codex_auto_review:!autoReview && legacy,expected_revision:status?.revision};
  async function run(work:()=>Promise<void>) {
    if (busy) return;
    setBusy(true);
    setMessage('');
    try { await work(); }
    catch (error) { setMessage(error instanceof Error ? error.message : t("操作失败，请刷新后重试", "Action failed. Refresh and retry.")); }
    finally { setBusy(false); }
  }
  async function refresh(cursor?:string) {
    setPreview(undefined);
    setTask(undefined);
    const data = await post<Status>('status',{cursor});
    setStatus(data);
    setRoot(data.root || paths[0] || '');
    setFiles(data.paths.join('\n'));
    setChecks(Object.values(data.checks));
    setMode(data.mode==='legacy'?'manual':data.mode);
    setLead(data.lead_id);
    setExpires(data.expires_at);
    setAccept(data.auto_accept);
    setRunners(data.runners);
    setLegacy(data.codex_auto_review);
    setAutoReview(data.reviewer==='codex');
  }
  function mutate(operation:string,fields:object) {
    void run(async()=>{ await post(operation,fields); await refresh(); setMessage(t("已更新", "Updated")); });
  }
  function decide(operation:string) {
    if (task) mutate(operation,{task_id:task.id,expected_version:task.state_version,integration_id:task.integration_id});
  }
  async function download() {
    if (task) await downloadCollaborationPatch(projectId, task.id);
  }
  const spec = task?.spec;
  return <details className="settings-block collaboration" onToggle={event=>{
    if (event.target !== event.currentTarget) return;
    if (event.currentTarget.open) void run(()=>refresh());
    else {setSecret(''); setTask(undefined);}
  }}>
    <summary>{t("Agent 协作与授权", "Agent collaboration & access")}</summary>
    <fieldset disabled={busy}>
      <div className="form-actions"><button className="button" onClick={()=>void run(()=>refresh())}>{t("刷新任务", "Refresh tasks")}</button>
        <span role="status">{busy ? t("正在处理…", "Processing…") : message}</span></div>
      {status && <>
        <p>{status.enabled ? t("已启用 · ", "Enabled · ")+status.model : t("协作未启用", "Collaboration disabled")} {t("· 策略 v", "· Policy v")}{status.revision}</p>
        {status.enabled && <p>{status.root} · {join(status.paths)}<br/>{t("语法检查 ·", "Syntax checks ·")} {join(Object.entries(status.checks).map(([id,file])=>id+' → '+file))}</p>}
        <details><summary>{t("设置执行范围", "Configure scope")}</summary>
          <label>{t("项目目录", "Project directory")}<select value={root} onChange={e=>{setRoot(e.target.value);setPreview(undefined);}}>
            {paths.map(path=><option key={path}>{path}</option>)}</select></label>
          <label>{t("允许的相对文件路径，每行一个", "Allowed relative paths, one per line")}<textarea rows={3} value={files} placeholder="src/example.py"
            onChange={e=>{setFiles(e.target.value);setChecks([]);setPreview(undefined);}}/></label>
          <p>{t("勾选允许执行 Python 语法检查的文件。写入任务至少需要一项检查。", "Choose files for Python syntax checks. Write tasks require at least one check.")}</p>
          {names.filter(name=>name.endsWith('.py')).map(name=><label key={name}><input type="checkbox" checked={checks.includes(name)}
            onChange={e=>{setPreview(undefined);setChecks(e.target.checked?[...checks,name]:checks.filter(v=>v!==name));}}/> {name}</label>)}
          <label>{t("授权模式", "Authorization")}<select value={mode} onChange={e=>{setMode(e.target.value);setPreview(undefined);setAccept(false);}}>
            <option value="manual">{t("手动 · 逐任务授权", "Manual · Approve each task")}</option><option value="semi">{t("半自动 · 写回前确认", "Assisted · Confirm before applying")}</option>
            <option value="autonomous">{t("自主 · 可单独允许写回", "Autonomous · Optional write-back")}</option></select></label>
          {mode!=='manual' && <><label>{t("可信主 Agent", "Trusted lead agent")}<select value={lead} onChange={e=>{setLead(e.target.value);setPreview(undefined);}}>
            <option value="">{t("选择已签发的凭证", "Select an issued credential")}</option>{status.leads.map(l=><option key={l.id} value={l.id}>{l.label} · {l.id.slice(0,8)}</option>)}
          </select></label>
          <button className="button" onClick={()=>{setExpires(Math.floor(Date.now()/1000)+86400);setPreview(undefined);}}>{t("授权 24 小时", "Authorize for 24 hours")}</button>
          <p>{expires ? t("到期时间 ", "Expires ")+new Date(expires*1000).toLocaleString() : t("请设置有效期", "Set expiration")}</p></>}
          {mode==='autonomous' && <label><input type="checkbox" checked={accept} onChange={e=>{setAccept(e.target.checked);setPreview(undefined);}}/>{t("允许审查通过且复验成功后自动写回原工作区", "Automatically apply changes after successful review and verification")}</label>}
          <fieldset><legend>{t("允许执行任务的 Agent", "Allowed executors")}</legend>
            {['claude','codex','cursor'].map(name=><label key={name}><input type="checkbox"
              checked={runners.includes(name)} disabled={runners.length===1 && runners.includes(name)}
              onChange={e=>{setPreview(undefined);setRunners(e.target.checked?[...runners,name]:runners.filter(n=>n!==name));}}/>
              {name==='claude'?'Claude Code':name==='codex'?'Codex CLI':'Cursor CLI'}</label>)}
          </fieldset>
          {runners.some(n=>n!=='claude') && <p>{t("Codex 和 Cursor 使用各自的默认模型。执行器接收授权文件和规则，返回完整文件，由 Hub 在隔离工作区写入。返工使用新会话。", "Codex and Cursor use their default models. Executors receive authorized files and rules and return complete files. Hub writes them to an isolated workspace. Rework uses a new session.")}</p>}
          <label><input type="checkbox" checked={autoReview}
            onChange={event => {setPreview(undefined);setAutoReview(event.target.checked);}} />
            {t("允许本机 Codex 审查所有来源的任务并要求返工", "Allow local Codex to review all tasks and request rework")}</label>
          {legacy && !autoReview && <label><input type="checkbox" checked onChange={()=>{setLegacy(false);setPreview(undefined);}}/>{t("保留旧策略，仅审查 Codex 来源", "Keep previous policy: review only Codex requests")}</label>}
          {autoReview && <p>{t("已授权任务的需求、差异和验证记录将交给本机 Codex 审查。", "Local Codex receives requirements, changes and checks for authorized tasks.")}</p>}
          <div className="form-actions"><button className="button" disabled={!root||!names.length}
            onClick={()=>void run(async()=>{setPreview(await post<Preview>('preview',policy));})}>{t("预览策略", "Preview policy")}</button>
            {status.enabled && <button className="button" onClick={()=>mutate('disable',{expected_revision:status.revision})}>{t("停用协作", "Disable collaboration")}</button>}</div>
          {preview && <div><p>{join(runners)} · {runners.includes('claude')?t("Claude 模型 ", "Claude model ")+preview.model:t("CLI 默认模型", "CLI default")} · {preview.root}<br/>{t("文件 ·", "Files ·")} {join(preview.paths)}<br/>{t("规则 ·", "Rules ·")} {join(preview.rules)}
            <br/>py_compile · {join(Object.values(preview.checks))}<br/>{t("单轮", "Per round")} {preview.attempt_seconds} {t("秒，总计", "s, total")} {preview.total_seconds} {t("秒，最多返工", "s, rework limit")} {preview.rework_limit} {t("次。", " rounds.")}</p>
            <button className="button primary" onClick={()=>mutate('configure',{...policy,preview_digest:preview.digest})}>{t("确认并启用策略", "Confirm and enable policy")}</button></div>}
        </details>
        <details onToggle={e=>{if(!e.currentTarget.open)setSecret('');}}><summary>{t("主 Agent 凭证（", "Lead credentials (")}{status.leads.length}）</summary>
          <p>{t("每个主 Agent 单独签发。仅将凭证配置到 MCP 请求头 X-Memory-Hub-Lead，保留原有读凭证。不要粘贴到对话或交给 Worker。", "Issue a separate credential per lead. Use it only in the X-Memory-Hub-Lead MCP header and keep the read credential. Never paste it in a chat or share it with a worker.")}</p>
          {status.leads.map(item=><div className="form-actions" key={item.id}>{item.label} · {item.id.slice(0,8)}
            <button className="button" onClick={()=>{setSecret('');mutate('revoke_lead',{lead_id:item.id});}}>{t("撤销", "Revoke")}</button></div>)}
          <div className="form-actions"><input aria-label={t("主 Agent 名称", "Lead name")} value={label} placeholder={t("主 Agent 名称", "Lead name")} onChange={e=>setLabel(e.target.value)}/>
            <button className="button" disabled={!label.trim()||!!secret} onClick={()=>void run(async()=>{
              const result=await post<{token:string}>('issue_lead',{label:label.trim()});
              setSecret(result.token);setLabel('');await refresh();
            })}>{t("签发凭证", "Issue credential")}</button></div>
          {secret && <label>{t("凭证仅显示一次，收起后隐藏", "Shown once. Hidden when collapsed.")}<input readOnly value={secret} onFocus={e=>e.target.select()}/></label>}
        </details>
        <h3>{t("协作任务", "Tasks")}</h3>
        {!status.items.length && <p>{t("还没有任务。主 Agent 提交提案后，可在这里核对并授权。", "No tasks yet. Review and authorize proposals from your lead here.")}</p>}
        {status.items.map(item=><button className="button task-row" key={item.id} onClick={()=>void run(async()=>{
          setTask(undefined); setTask(await post<Task>('detail',{task_id:item.id}));
        })}>{item.column} · {item.goal} · {item.id.slice(0,8)}</button>)}
        {status.next_cursor && <button className="button" onClick={()=>void run(()=>refresh(status.next_cursor))}>{t("下一页", "Next page")}</button>}
        {task && spec && <section>
          <h3>{task.column} {t("· 需求 v", "· Request v")}{task.revision} · {task.id}</h3>
          <p>{t("来源自报为", "Self-reported source")} {spec.lead_ref.lead_tool} → {spec.worker_runner} {t("· 策略 v", "· Policy v")}{spec.policy_revision}</p>
          <p className="task-text">{spec.goal}</p><p className="task-text">{t("验收要求 ·", "Acceptance criteria ·")} {spec.acceptance}</p>
          <p>{t("范围 ·", "Scope ·")} {join(spec.allowed_paths)}<br/>{t("检查 ·", "Checks ·")} {join(spec.allowed_commands)}<br/>{t("未跟踪文件 ·", "Untracked files ·")} {join(spec.selected_untracked)}
            <br/>{t("历史证据 ·", "Past evidence ·")} {join(spec.history_evidence_refs)}</p>
          {task.wait_reason && <p>{t("等待原因 ·", "Waiting for ·")} {task.wait_reason}</p>}
          <p>{task.resume_summary}</p>
          <div className="form-actions"><button className="button" onClick={()=>void run(async()=>{
            await navigator.clipboard.writeText(task.resume_summary);setMessage(t("已复制接续摘要", "Summary copied"));
          })}>{t("复制接续摘要", "Copy handoff summary")}</button>
          {task.state==='proposed' && <>
            <p>{spec.readonly?t("只读执行。", "Read-only execution."):t("授权后将使用本机模型配置执行。主 Agent 审查通过后可写入原工作区，保留为未提交改动。", "Uses local model settings after approval. Lead-approved changes may be written to the workspace without committing.")}</p>
            <button className="button primary" disabled={!status.enabled||spec.policy_revision!==status.revision} onClick={()=>decide('approve')}>{t("授权本次执行", "Authorize this run")}</button>
            <button className="button" onClick={()=>decide('reject')}>{t("拒绝", "Reject")}</button></>}
          {task.wait_reason==='accept_changes' && <button className="button" onClick={()=>decide('accept_changes')}>{t("复验并写回原工作区", "Verify and apply to workspace")}</button>}
          {task.wait_reason==='execution_error' && <button className="button" onClick={()=>decide('resume')}>{t("恢复执行", "Resume execution")}</button>}
          {task.wait_reason==='patch_confirmation' && <><button className="button" onClick={()=>void run(download)}>{t("下载补丁", "Download patch")}</button>
            <button className="button" onClick={()=>decide('accept_patch')}>{t("已手动应用，核验补丁", "Applied manually, verify patch")}</button></>}
          {['active','authorized'].includes(task.state) && <button className="button" onClick={()=>decide('cancel')}>{t("取消任务", "Cancel task")}</button>}
          </div>
        </section>}
      </>}
    </fieldset>
  </details>;
}
