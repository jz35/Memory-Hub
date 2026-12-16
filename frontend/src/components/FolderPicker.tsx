import {t} from '../i18n';
import React, {useEffect, useId, useRef, useState} from 'react';
import {Icon} from './Icon';

declare global {
  interface Window {
    pywebview?: {state?: {memoryHubFolderRequest?: {id: string; multiple: boolean}}};
  }
}

type FolderResult = {id: string; paths?: string[]; error?: string};

function chooseNativeFolders(multiple: boolean): Promise<string[]> {
  const state = window.pywebview?.state;
  if (!state) return Promise.resolve([]);
  return new Promise((resolve, reject) => {
    const id = window.crypto.randomUUID();
    const received = (event: Event) => {
      const result = (event as CustomEvent<FolderResult>).detail;
      if (result.id !== id) return;
      window.removeEventListener('memoryhub:folder-result', received);
      if (result.error) reject(new Error(result.error));
      else resolve(result.paths ?? []);
    };
    window.addEventListener('memoryhub:folder-result', received);
    try {state.memoryHubFolderRequest = {id, multiple};}
    catch (error) {
      window.removeEventListener('memoryhub:folder-result', received);
      reject(error);
    }
  });
}

type Props = {label: string; paths: string[]; onChange: (paths: string[]) => void; multiple?: boolean; disabled?: boolean; name?: string};

export function FolderPicker({label, paths, onChange, multiple = false, disabled = false, name}: Props) {
  const id = useId();
  const zone = useRef<HTMLDivElement>(null);
  const [native, setNative] = useState(Boolean(window.pywebview?.state));
  const [selecting, setSelecting] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState('');
  const [manualPaths, setManualPaths] = useState(paths.join('\n'));
  const savedPaths = JSON.stringify(paths);
  useEffect(() => {setManualPaths(paths.join('\n'));}, [savedPaths]);
  const unavailable = disabled || selecting;
  const accept = (selected: string[]) => {
    if (!selected.length) return;
    if (!multiple && selected.length > 1) {setError(t("请一次选择一个项目文件夹", "Choose one project folder at a time")); return;}
    setError('');
    onChange(multiple ? [...new Set([...paths, ...selected])] : selected);
  };
  useEffect(() => {
    const ready = () => setNative(Boolean(window.pywebview?.state));
    window.addEventListener('pywebviewready', ready);
    ready();
    return () => window.removeEventListener('pywebviewready', ready);
  }, []);
  useEffect(() => {
    const dropped = (event: Event) => {
      const detail = (event as CustomEvent<{paths?: string[]; error?: string; x: number; y: number}>).detail;
      const target = document.elementFromPoint(detail.x, detail.y)?.closest('[data-folder-target]');
      if (target !== zone.current || unavailable) return;
      setDragging(false);
      if (detail.error) setError(detail.error);
      else if (detail.paths) accept(detail.paths);
    };
    window.addEventListener('memoryhub:folders', dropped);
    return () => window.removeEventListener('memoryhub:folders', dropped);
  }, [paths, onChange, multiple, unavailable]);
  const choose = async () => {
    if (!native) return;
    setSelecting(true); setError('');
    try {accept(await chooseNativeFolders(multiple));}
    catch (e) {setError(e instanceof Error ? e.message : t("文件夹选择未完成，请重试", "Folder selection incomplete. Try again."));}
    finally {setSelecting(false);}
  };
  return <div className="folder-picker">
    {multiple ? <strong id={id}>{label}</strong> : <label htmlFor={id}>{label}</label>}
    {!multiple && <input id={id} name={name} value={paths[0] || ''} disabled={unavailable} required
      placeholder={t("选择文件夹，或粘贴完整路径", "Choose a folder or paste its full path")} onChange={e => {setError(''); onChange([e.target.value]);}}/>}
    <div ref={zone} data-folder-target={id} role="group" aria-label={`${label}${t('文件夹导入', ' folder import')}`}
      className={'folder-drop' + (dragging ? ' dragging' : '')}
      onDragOver={e => {e.preventDefault(); if (!unavailable) setDragging(true);}}
      onDragLeave={e => {if (!e.currentTarget.contains(e.relatedTarget as Node)) setDragging(false);}}
      onDrop={e => {e.preventDefault(); setDragging(false); if (!native) setError(t("请在桌面客户端中拖入文件夹，浏览器中可粘贴完整路径", "Drop a folder in the desktop app or paste its path in the browser"));}}>
      <span className="folder-drop-hint"><Icon name="folder"/>{native ? t("将文件夹拖到这里，或点击选择", "Drop a folder here or click to choose") : t("在桌面客户端中选择或拖入文件夹", "Select or drag a folder in the desktop app")}</span>
      <button type="button" className="button" disabled={unavailable || !native} onClick={() => void choose()}>
        {selecting ? t("正在选择…", "Selecting…") : t("选择文件夹", "Choose folder")}
      </button>
    </div>
    {multiple && <>
      <ul className="folder-paths" aria-labelledby={id}>{paths.map((path, index) => <li key={`${index}:${path}`}>
        <code>{path}</code><button type="button" className="text-button" disabled={unavailable}
          aria-label={`${t('移除目录 ', 'Remove folder ')}${path}`} onClick={() => onChange(paths.filter((_, i) => i !== index))}>{t("移除", "Remove")}</button>
      </li>)}</ul>
      {!paths.length && <small>{t("尚未添加根目录，自动识别处于关闭状态。", "Auto-discovery is off. Add a root folder to enable it.")}</small>}
      <details><summary>{t("手动填写路径", "Enter path manually")}</summary><label>{t("项目根目录（每行一个，留空则关闭）", "Project roots (one per line, leave blank to disable)")}
        <textarea aria-label={t("项目根目录（每行一个，留空则关闭）", "Project roots (one per line, leave blank to disable)")} rows={3} value={manualPaths} disabled={unavailable}
          onChange={e => setManualPaths(e.target.value)}
          onBlur={() => onChange([...new Set(manualPaths.split('\n').map(p => p.trim()).filter(Boolean))])}/>
      </label></details>
    </>}
    {error && <p className="folder-error" role="alert">{error}</p>}
  </div>;
}

export function RootFolderSettings({roots, history, busy, save}: {
  roots: string[]; history: boolean; busy: boolean; save: (roots: string[], history: boolean) => void;
}) {
  const [paths, setPaths] = useState(roots);
  const [includeHistory, setIncludeHistory] = useState(history);
  const savedRoots = JSON.stringify(roots);
  useEffect(() => {setPaths(roots); setIncludeHistory(history);}, [savedRoots, history]);
  return <form className="auto-form" onSubmit={e => {e.preventDefault(); save(paths, includeHistory);}}>
    <FolderPicker label={t("项目根目录", "Project roots")} paths={paths} onChange={setPaths} multiple disabled={busy}/>
    <label className="checkbox"><input type="checkbox" checked={includeHistory} disabled={busy}
      onChange={e => setIncludeHistory(e.target.checked)}/>{t("新项目同时补录已有会话", "Import existing conversations for new projects")}</label>
    <div><button className="button" disabled={busy}>{t("保存", "Save")}</button></div>
  </form>;
}
