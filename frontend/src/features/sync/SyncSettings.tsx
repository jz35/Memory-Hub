import {t} from '../../i18n';
import React, {useEffect, useState} from 'react';

type Project = {id:string; name:string; enabled:number; global_id:string|null; sync_enabled:number; sync_configured:number; paths:string[]};
type RemoteProject = {global_id:string; messages:number};
type Device = {device_id:string; name:string; is_local:boolean; pending:boolean};
type Status = {state:string; error?:string; pending?:number; backfill_remaining?:number; last_success?:string; base_url:string; device_id:string; devices:Device[]; device_names_supported?:boolean; device_names_error?:string; projects:Project[]; remote_unbound?:RemoteProject[]};
type Preview = {preview_id:string; project_id:string; global_id:string; paths:string[]; root_id:string; relative_path:string; messages:number; estimated_bytes:number};
type Props = {api:<T>(path:string, body?:unknown)=>Promise<T>; changed:()=>Promise<void>};
const states:Record<string,string> = {get disabled() { return t("尚未连接", "Disconnected"); }, get ready() { return t("已连接", "Connected"); }, get paused() { return t("已暂停", "Paused"); }, get halted() { return t("已暂停，需先对账", "Paused for reconciliation"); }, get error() { return t("同步未完成", "Sync incomplete"); }, get configuration_error() { return t("同步配置无法读取", "Cannot read sync configuration"); }};
const errors:Record<string,string> = {get timeout() { return t("连接超时，将自动重试", "Connection timed out. Retrying automatically."); }, get network() { return t("网络不可用，将自动重试", "Network unavailable. Retrying automatically."); }, get authentication() { return t("设备凭据无效或已撤销", "Device credential invalid or revoked"); }, get permission() { return t("设备无权访问此项目", "Device lacks access to this project"); }, get epoch_changed() { return t("服务器已恢复备份。需管理员完成删除与设备撤销对账后再恢复", "Server restored. An admin must reconcile deletions and device revocations before resuming."); }, get identity_reconciliation_required() { return t("数据库来自另一设备，需要先核对设备身份与待上传记录", "Database from another device. Verify identity and pending uploads first."); }, get server_paused() { return t("服务器暂停上传，等待管理员处理", "Uploads paused pending admin action"); }, get local() { return t("本地导入未完成，记录与队列已保留", "Local import incomplete. Records and queue preserved."); }, get protocol() { return t("服务器响应不符合协议", "Invalid server response"); }, get size_limit() { return t("记录超过传输限制，原文仍保留在队列", "Transfer limit exceeded. Original remains queued."); }};
export function SyncSettings({api,changed}:Props) {
  const [status,setStatus]=useState<Status|null>(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [notice,setNotice]=useState('');
  const [preview,setPreview]=useState<Preview|null>(null);
  const [history,setHistory]=useState(false);
  const [confirmed,setConfirmed]=useState(false);
  const [editing,setEditing]=useState('');
  const [deviceName,setDeviceName]=useState('');
  const refresh=async()=>setStatus(await api<Status>('sync'));
  useEffect(()=>{let active=true;const load=()=>void api<Status>('sync').then(s=>{if(active)setStatus(s);}).catch(e=>{if(active)setError(e.message);});load();const timer=setInterval(load,5000);return()=>{active=false;clearInterval(timer);};},[]);
  const perform=async(body:unknown)=>{setBusy(true);setError('');setNotice('');try{const value=await api<Status>('sync',body);setStatus(value);await changed();setNotice(t("同步设置已更新", "Sync settings updated"));return true;}catch(e){setError(e instanceof Error?e.message:String(e));return false;}finally{setBusy(false);}};
  const connected=Boolean(status?.base_url);
  const active=connected&&status?.state!=='paused';
  return <section className="settings-page sync-settings"><div className="section-title"><h2>{t("多设备同步", "Device sync")}</h2><p>{t("仅同步你明确启用的项目。聊天原文和工具记录会发送到你配置的服务器，服务器可以读取内容。", "Only enabled projects sync. Your configured server receives and can read chat content and tool records.")}</p></div>
    {error&&<div className="banner error" role="alert">{error}</div>}{notice&&<div className="banner success" role="status">{notice}</div>}
    <div className="settings-block"><h3>{t("连接与状态", "Connection & status")}</h3><p><strong>{states[status?.state||'']||t("正在读取状态…", "Loading status…")}</strong></p>
      {status&&<><p>{t("本机设备：", "This device: ")}<strong>{status.devices?.find(d=>d.is_local)?.name || t("本机设备", "This device")}</strong></p>{connected&&<p>{t("服务器：", "Server: ")}<code>{status.base_url}</code></p>}<p>{t("最近成功：", "Last success: ")}{status.last_success?new Date(status.last_success).toLocaleString(document.documentElement.lang):t("尚无成功记录", "Never")} {t("· 待上传", "· Pending uploads")} {status.pending??'—'} {t("项 · 待回填", " items · Pending import")} {status.backfill_remaining??'—'} {t("条", " records")}</p></>}
      {status?.error&&<p role="status">{errors[status.error]||`${t('同步失败：', 'Sync failed: ')}${status.error}${t('。队列已保留，请检查服务器连接和授权。', '. Queue preserved. Check server connectivity and permissions.')}`}</p>}
      {status?.state==='halted'&&<p>{t("普通“继续同步”不会解除恢复保护。完成管理员对账后，按恢复文档操作。", "Resume does not clear recovery protection. Follow the recovery guide after admin reconciliation.")}</p>}
      {!connected?<form onSubmit={e=>{e.preventDefault();const form=e.currentTarget;const f=new FormData(form);const code=String(f.get('code'));form.reset();void perform({operation:'connect',base_url:String(f.get('url')).trim(),code});}}>
        <label>{t("服务器地址", "Server address")}<input name="url" type="url" placeholder="https://sync.example.com" required/></label>
        <label>{t("一次性配对码", "One-time pairing code")}<input name="code" type="password" autoComplete="off" required/></label><p className="muted">{t("使用服务器管理员生成的配对码。连接后不会自动启用项目。", "Use the server admin’s code. Connecting does not enable projects.")}</p><button className="button primary" disabled={busy||!status||status.state==='configuration_error'}>{t("连接服务器", "Connect")}</button>
      </form>:<div className="inline-actions"><button className="button" disabled={busy||!active} onClick={()=>void perform({operation:'run'})}>{t("立即同步", "Sync now")}</button><button className="button" disabled={busy} onClick={()=>void perform({operation:active?'pause':'resume'})}>{active?t("暂停全部同步", "Pause all sync"):t("继续同步", "Resume sync")}</button><button className="button subtle" disabled={busy} onClick={()=>void refresh().catch(e=>setError(e.message))}>{t("刷新状态", "Refresh status")}</button></div>}
      {status?.state==='configuration_error'&&<p>{t("同步配置损坏。本地采集与查询仍可使用，请检查数据目录中的同步配置。", "Sync configuration damaged. Local capture and search still work. Check the sync configuration in your data folder.")}</p>}
      <p className="muted">{t("暂停保留本机历史和待上传队列。全局删除可能要等所有相关设备和项目恢复同步后才传播完成。", "Pausing retains local history and queued uploads. Global deletions may require all devices and projects to resume syncing.")}</p>
    </div>
    <div className="settings-block"><h3>{t("设备名称", "Device name")}</h3><p>{t("为每台设备设置容易辨认的名称。名称会在下次同步时更新到其他设备，已有会话的归属保持一致。", "Choose a recognizable name for each device. Changes propagate on the next sync without reassigning chats.")}</p>
      {status?.device_names_supported===false&&<p role="status">{t("同步服务器尚不支持设备名称。修改会保存在本机，服务器升级后自动同步。", "Server lacks device names. Changes stay local until the server upgrades.")}</p>}
      {status?.device_names_error&&<p role="status">{t("设备名称暂未同步，将自动重试。你可以继续查看本机记录。", "Name sync pending. Retrying automatically. Local records remain available.")}</p>}
      {status?.devices?.map(d=><div className="device-row" key={d.device_id}>
        <div className="device-description"><strong>{d.name}</strong><small>{d.is_local?t("本机", "Local"):t("其他设备", "Other devices")}{d.pending?t(" · 名称待同步", " · Name pending"):''}</small><details><summary>{t("设备标识", "Device ID")}</summary><code>{d.device_id}</code></details></div>
        {editing===d.device_id?<form onSubmit={e=>{e.preventDefault();void perform({operation:'rename_device',device_id:d.device_id,name:deviceName}).then(saved=>{if(saved){setEditing('');setNotice(t("设备名称已保存，将在启用同步后自动更新其他设备", "Device name saved. Other devices update when sync is enabled."));}});}}>
          <label>{t("新的设备名称", "New device name")}<input value={deviceName} onChange={e=>setDeviceName(e.target.value)} maxLength={64} required autoFocus disabled={busy}/></label>
          <div className="inline-actions"><button className="button primary" disabled={busy||!deviceName.trim()}>{t("保存名称", "Save name")}</button><button type="button" className="button subtle" disabled={busy} onClick={()=>setEditing('')}>{t("取消", "Cancel")}</button></div>
        </form>:<button className="button" disabled={busy} aria-label={`${t('重命名设备 ', 'Rename device ')}${d.name}`} onClick={()=>{setEditing(d.device_id);setDeviceName(d.name);}}>{t("重命名", "Rename")}</button>}
      </div>)}
    </div>
    <div className="settings-block"><h3>{t("选择同步项目", "Choose projects")}</h3><p>{t("两台设备使用相同的逻辑根名称和项目相对路径，对应到同一个项目；本机目录可以不同。每次绑定前都会展示对应关系。", "Match logical root names and relative paths across devices. Local folders can differ. Review the mapping before linking.")}</p>
      {status?.projects.map(p=><div className="sync-project" key={p.id}><h4>{p.name} <small>{p.sync_configured?(p.sync_enabled?t("已启用", "Enabled"):t("已暂停", "Paused")):t("未启用", "Disabled")}</small></h4>{p.paths.map(path=><code className="path-line" key={path}>{path}</code>)}
        {p.sync_configured?<><p>{t("云端项目：", "Cloud project: ")}<code>{p.global_id}</code></p><button className="button" disabled={busy||!active||!p.enabled} onClick={()=>void perform({operation:p.sync_enabled?'pause_project':'resume_project',project_id:p.id})}>{p.sync_enabled?t("暂停此项目", "Pause project"):t("继续此项目", "Resume project")}</button></>:<form className="sync-bind-form" onSubmit={e=>{e.preventDefault();const f=new FormData(e.currentTarget);setBusy(true);setError('');setPreview(null);void api<Preview>('sync',{operation:'preview',project_id:p.id,root_id:String(f.get('root')).trim(),relative_path:String(f.get('relative')).trim()}).then(value=>{setPreview(value);setHistory(false);setConfirmed(false);}).catch(e=>setError(e.message)).finally(()=>setBusy(false));}}>
          <label>{t("逻辑根名称", "Logical root name")}<input name="root" placeholder={t("例如 personal-projects", "e.g. personal-projects")} required/></label><label>{t("项目相对路径", "Relative project path")}<input name="relative" placeholder={t("例如 Memory-Hub", "e.g. Memory-Hub")} required/></label><button className="button" disabled={busy||!active||!p.enabled}>{t("检查对应关系与历史", "Check mapping and history")}</button></form>}
      </div>)}
      {!status?.projects.length&&<p>{t("先创建本地项目，再选择需要同步的项目。", "Create a local project first.")}</p>}
    </div>
    {Boolean(status?.remote_unbound?.length)&&<div className="settings-block"><h3>{t("云端待接收", "Awaiting import")}</h3><p>{t("其他设备已同步下列项目，本机尚未绑定。记录已暂存在本机，不进入检索。新建对应的本地项目，并使用与来源设备相同的逻辑根和相对路径绑定后自动导入。", "Other devices synced these projects. Records are staged locally outside search. Create and link a local project with the same logical root and relative path to import them.")}</p>
      {status?.remote_unbound?.map(r=><p className="sync-project" key={r.global_id}>{t("云端项目", "Cloud project")} <code>{r.global_id}</code> · {r.messages} {t("条记录", " records")}</p>)}
    </div>}
    {preview&&<div className="settings-block sync-preview" role="region" aria-label={t("确认同步项目", "Confirm project sync")}><h3>{t("确认项目对应关系", "Confirm mapping")}</h3><p>{t("本地项目：", "Local project: ")}{status?.projects.find(p=>p.id===preview.project_id)?.name}</p>{preview.paths.map(p=><code className="path-line" key={p}>{p}</code>)}<p>{t("云端：", "Cloud: ")}{preview.root_id} / {preview.relative_path}</p><code>{preview.global_id}</code><p>{t("本机已有", "Local history: ")} {preview.messages} {t("条记录，预计载荷约", " records, estimated payload ")} {preview.estimated_bytes<1024*1024?`${(preview.estimated_bytes/1024).toFixed(1)} KiB`:`${(preview.estimated_bytes/1024/1024).toFixed(2)} MiB`}{t("（含工具证据；实际传输量可能不同）。", " (including tool evidence; actual transfer may vary).")}</p>
      <label><input type="radio" name="history-range" checked={!history} onChange={()=>setHistory(false)}/> {t("仅同步后续记录", "Future records only")}</label><label><input type="radio" name="history-range" checked={history} onChange={()=>setHistory(true)}/> {t("包含已有历史", "Include history")}</label>
      <p className="muted">{t("旧版已经整段删除的会话可能无法追溯项目归属，其删除记录不会猜测传播。手动复制原生日志到另一设备重新采集也不会自动去重。", "Older deleted chats may lack project attribution. Unattributed deletions are not propagated. Recapturing copied logs does not deduplicate them.")}</p>
      <label className="checkbox"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)}/>{t("我已核对两端项目对应关系，同意按所选范围上传原文和工具记录", "I verified the mapping and consent to upload transcripts and tool records within this scope")}</label><div className="inline-actions"><button className="button primary" disabled={busy||!confirmed||!active} onClick={()=>{setBusy(true);setError('');void api<Status>('sync',{operation:'enable',preview_id:preview.preview_id,include_history:history,confirm:true}).then(async s=>{setStatus(s);setPreview(null);await changed();setNotice(t("此项目已启用同步", "Sync enabled for this project"));}).catch(e=>setError(e.message)).finally(()=>setBusy(false));}}>{t("确认并启用此项目", "Confirm and enable")}</button><button className="button subtle" disabled={busy} onClick={()=>setPreview(null)}>{t("取消", "Cancel")}</button></div>
    </div>}
  </section>;
}
