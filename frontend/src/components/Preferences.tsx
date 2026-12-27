import {t} from '../i18n';
import {useLayoutEffect, useRef, useState, type ReactNode} from 'react';
import {Icon} from './Icon';
import type {Language} from '../i18n';

type Props = {
  language: Language;
  changeLanguage: (value: Language) => void;
  version: string;
  fontSize?: number;
  onChangeFontSize?: (value: number) => void;
  outlineOpen?: boolean;
  onToggleOutline?: (value?: boolean) => void;
  close: () => void;
  feedback: string;
  appearance: ReactNode;
  integration: ReactNode;
  sync: ReactNode;
};

export function Preferences({
  language, changeLanguage, version, fontSize = 16, onChangeFontSize,
  outlineOpen = true, onToggleOutline, close, feedback, appearance, integration, sync,
}: Props) {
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
          <p className="prefs-subtitle">{t("适用于所有项目", "Applies to every project")}</p>
          <h3 className="prefs-group">{t("外观与语言", "Appearance & language")}</h3>
          <label className="appearance-setting"><span>{t("语言", "Language")}</span>
            <select value={language} onChange={event => changeLanguage(event.target.value as Language)}>
              <option value="zh-CN">简体中文</option><option value="en">English</option>
            </select>
          </label>
          {appearance}
          <h3 className="prefs-group">{t("阅读", "Reading")}</h3>
          <div className="pref-row">
            <div>
              <strong>{t("对话字号", "Conversation font size")}</strong>
              <p>{t("调整阅读区的正文字号（14–22 px）", "Adjust transcript body size (14–22 px)")}</p>
            </div>
            <div className="pref-stepper">
              <button type="button" className="icon-button" disabled={fontSize <= 14}
                aria-label={t("减小字号", "Decrease font size")}
                onClick={() => onChangeFontSize?.(fontSize - 1)}><Icon name="minus"/></button>
              <span className="font-size-readout">{fontSize} px</span>
              <button type="button" className="icon-button" disabled={fontSize >= 22}
                aria-label={t("增大字号", "Increase font size")}
                onClick={() => onChangeFontSize?.(fontSize + 1)}><Icon name="plus"/></button>
            </div>
          </div>
          <div className="pref-row">
            <div>
              <strong>{t("显示对话目录", "Show conversation outline")}</strong>
              <p>{t("在阅读区右侧显示本次对话的提问目录", "Display question outline beside the transcript")}</p>
            </div>
            <button type="button" role="switch" aria-checked={outlineOpen}
              aria-label={t("显示对话目录", "Show conversation outline")}
              className="v4-switch" onClick={() => onToggleOutline?.(!outlineOpen)}>
              <span aria-hidden="true"/>
            </button>
          </div>
        </>}
        {tab === 1 && integration}
        {tab === 2 && sync}
        {tab === 3 && <p>{t("记录保存在本机。启用多设备同步后，所选项目的对话和工具记录会发送到你配置的服务器。请在项目设置中管理项目路径与导出。", "Records are stored locally. Sync sends selected chats and tool logs to your configured server. Manage paths and exports in project settings.")}</p>}
        {tab === 4 && <p>Memory Hub · v{version}</p>}
      </div>
    </div>
  </dialog>;
}
