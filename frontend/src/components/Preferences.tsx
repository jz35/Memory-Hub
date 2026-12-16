import {t} from '../i18n';
import {useLayoutEffect, useRef, useState, type ReactNode} from 'react';
import {Icon} from './Icon';
import type {Language} from '../i18n';

type Props = {
  language: Language;
  changeLanguage: (value: Language) => void;
  version: string;
  close: () => void;
  feedback: string;
  appearance: ReactNode;
  integration: ReactNode;
  sync: ReactNode;
};

export function Preferences({language, changeLanguage, version, close, feedback, appearance, integration, sync}: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [tab, select] = useState(0);
  const pages = [t("常规", "General"), t("自动识别与全局接入", "Discovery & tools"), t("多设备同步", "Device sync"), t("数据与隐私", "Data & privacy"), t("关于", "About")];
  useLayoutEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);
  return <dialog className="preferences" ref={dialog} aria-label={t("设置", "Settings")} onCancel={close}>
    <header><h2>{t("设置", "Settings")}</h2><button className="icon-button" aria-label={t("关闭设置", "Close settings")} onClick={close}><Icon name="close"/></button></header>
    <div className="preferences-body">
      <nav>{pages.map((label, i) => <button key={i} aria-current={i === tab ? 'page' : undefined}
        onClick={() => select(i)}>{label}</button>)}</nav>
      <div className="preferences-content" key={tab}>
        {feedback && <p role="status" className="banner">{feedback}</p>}
        {tab !== 2 && <h2>{pages[tab]}</h2>}
        {tab === 0 && <>
          <label className="appearance-setting"><span>{t("语言", "Language")}</span>
            <select value={language} onChange={event => changeLanguage(event.target.value as Language)}>
              <option value="zh-CN">简体中文</option><option value="en">English</option>
            </select>
          </label>
          {appearance}
        </>}
        {tab === 1 && integration}
        {tab === 2 && sync}
        {tab === 3 && <p>{t("记录保存在本机。启用多设备同步后，所选项目的对话和工具记录会发送到你配置的服务器。请在项目设置中管理项目路径与导出。", "Records are stored locally. Sync sends selected chats and tool logs to your configured server. Manage paths and exports in project settings.")}</p>}
        {tab === 4 && <p>Memory Hub · v{version}</p>}
      </div>
    </div>
  </dialog>;
}
