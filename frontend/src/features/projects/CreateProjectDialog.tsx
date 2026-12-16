import {t} from '../../i18n';
import type {FormEvent, RefObject} from 'react';
import type {HubState} from '../../api/types';
import {FolderPicker} from '../../components/FolderPicker';
import {Icon} from '../../components/Icon';

type Props = {
  hub: HubState | null;
  busy: boolean;
  dialog: RefObject<HTMLElement | null>;
  projectPath: string;
  projectName: string;
  setProjectName: (value: string) => void;
  selectProjectPath: (paths: string[]) => void;
  close: () => void;
  submit: (name: string) => Promise<void>;
};

function pathKey(path: string) {
  const normalized = path.replaceAll('\\', '/').replace(/\/+$/, '');
  return /^[a-z]:\//i.test(normalized) || normalized.startsWith('//') ? normalized.toLowerCase() : normalized;
}

export function CreateProjectDialog({hub, busy, dialog, projectPath, projectName, setProjectName, selectProjectPath,
  close, submit}: Props) {
  const exists = hub?.projects.some(project => project.paths.some(path => pathKey(path) === pathKey(projectPath)));
  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!busy && projectPath.trim()) void submit(projectName);
  }

  return <div className="modal-backdrop">
    <section ref={dialog} className="modal" role="dialog" aria-modal="true" aria-labelledby="create-title">
      <button className="icon-button modal-close" aria-label={t("关闭新建项目", "Close new project")} onClick={close} disabled={busy}><Icon name="close"/></button>
      <h2 id="create-title">{t("新建项目", "New project")}</h2>
      <p>{t("选择本地项目目录，创建后自动检测会话来源。", "Choose a local folder. Sources will be detected automatically.")}</p>
      <form onSubmit={handleSubmit}>
        <label>{t("项目名称", "Project name")}<input name="name" placeholder={t("选择文件夹后自动填写", "Filled from folder name")}
          value={projectName} onChange={event => setProjectName(event.target.value)}
          disabled={busy} required autoFocus/></label>
        <FolderPicker label={t("本地项目目录", "Local project folder")} name="path" paths={projectPath ? [projectPath] : []}
          onChange={selectProjectPath} disabled={busy}/>
        <div className="modal-actions">
          <button type="button" className="button subtle" disabled={busy} onClick={close}>{t("取消", "Cancel")}</button>
          <button className="button primary" type="submit" disabled={busy || !projectPath}>
            {exists ? t("打开项目", "Open project") : t("创建项目", "Create project")}
          </button>
        </div>
      </form>
    </section>
  </div>;
}
