import {t} from '../../i18n';
import {CollaborationSettings} from './CollaborationSettings';
import {useState, type FormEvent} from 'react';
import type {Project, Topic} from '../../api/types';
import {FolderPicker} from '../../components/FolderPicker';

type Props = {
  selected: Project;
  projectId: string;
  busy: boolean;
  topics: Topic[];
  extraPaths: string[];
  setExtraPaths: (paths: string[]) => void;
  run: (action: () => Promise<void>, message?: string) => Promise<void>;
  act: (body: unknown) => Promise<Record<string, unknown>>;
  download: () => Promise<void>;
  openTopic: (topicId: string) => void;
};

function TopicRow({topic, topics, projectId, busy, run, act, openTopic}:
  Pick<Props, 'projectId' | 'busy' | 'topics' | 'run' | 'act' | 'openTopic'> & {topic: Topic}) {
  const [draft, setDraft] = useState<string | null>(null);
  const candidate = topic.state === 'provisional';
  const targets = topics.filter(target => target.id !== topic.id);
  const apply = (action: string, fields: Record<string, string>, notice: string, onSuccess?: () => void) =>
    void run(async () => {
      await act({action, project_id: projectId, topic_id: topic.id, ...fields});
      onSuccess?.();
    }, notice);

  return <div className="topic-row">
    {draft === null ? <span className="topic-review-label">
      <button className="text-button topic-title" onClick={() => openTopic(topic.id)}>{topic.name}</button>
      <small>{topic.session_count} {t("个会话", " chats")}{topic.representative_question && ' · ' + topic.representative_question}</small>
    </span> : <form className="topic-rename" onSubmit={event => {
          event.preventDefault();
          apply('topic_rename', {name: draft.trim()}, t("主题已重命名", "Topic renamed"), () => setDraft(null));
        }}>
          <input aria-label={t("主题名称 ", "Topic name ") + topic.name} value={draft} maxLength={200}
            onChange={event => setDraft(event.target.value)} required/>
          <button className="text-button" disabled={busy || !draft.trim()}>{t("保存", "Save")}</button>
          <button className="text-button" type="button" onClick={() => setDraft(null)}>{t("取消", "Cancel")}</button>
        </form>}
    <div className="topic-actions">
      {candidate && <button className="button subtle" disabled={busy}
        onClick={() => apply('topic_confirm', {}, t("主题已确认", "Topic confirmed"))}>{t("确认", "Confirm ")}</button>}
      {draft === null && <button className="text-button" disabled={busy} onClick={() => setDraft(topic.name)}>{t("重命名", "Rename")}</button>}
      {!!targets.length && <form onSubmit={event => {
        event.preventDefault();
        const target = String(new FormData(event.currentTarget).get('target') || '');
        if (target && window.confirm(t("将此主题合并到所选主题？原文会保留。", "Merge into the selected topic? Original messages are retained."))) {
          apply('topic_merge', {source_topic_id: topic.id, target_topic_id: target}, t("主题已合并", "Topics merged"));
        }
      }}>
        <select name="target" aria-label={t("合并目标 ", "Merge target ") + topic.name} defaultValue="" required disabled={busy}>
          <option value="">{t("合并到…", "Merge into…")}</option>
          {targets.map(target => <option key={target.id} value={target.id}>{target.name}</option>)}
        </select>
        <button className="text-button" disabled={busy}>{t("合并", "Merge")}</button>
      </form>}
      {candidate && <button className="text-button" disabled={busy} onClick={() => {
        if (window.confirm(t("忽略此候选主题？会保留原始会话。", "Ignore this suggestion? Original chats are retained."))) apply('topic_archive', {}, t("已忽略候选主题", "Suggestion ignored"));
      }}>{t("忽略", "Ignore")}</button>}
    </div>
  </div>;
}

export function ProjectSettings({selected, projectId, busy, topics, extraPaths, setExtraPaths,
  run, act, download, openTopic}: Props) {
  const primaryPath = selected.primary_path;
  const projectPaths = primaryPath
    ? [primaryPath, ...selected.paths.filter(path => path !== primaryPath)] : selected.paths;
  const topicProps = {topics, projectId, busy, run, act, openTopic};
  const confirmed = topics.filter(topic => topic.state === 'confirmed');
  const candidates = topics.filter(topic => topic.state === 'provisional');
  const addPath = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const path = String(new FormData(event.currentTarget).get('path'));
    void run(async () => {await act({action: 'path_add', project_id: projectId, path}); setExtraPaths([]);}, t("项目路径已添加", "Project path added"));
  };
  const addTopic = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const name = String(new FormData(event.currentTarget).get('name'));
    void run(async () => {await act({action: 'topic_add', project_id: projectId, name});}, t("主题已创建", "Topic created"));
  };
  const backup = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const path = String(new FormData(event.currentTarget).get('path'));
    void run(async () => {await act({action: 'backup', path});}, t("一致性数据库备份已创建", "Consistent database snapshot created"));
  };
  return <section className="settings-page"><div className="section-title"><h2>{t("项目设置", "Project settings")}</h2><p>{t("保留项目边界，随时核对原文。", "Manage project scope and check original records.")}</p></div><div className="settings-block"><h3>{t("项目路径", "Project paths")}</h3><div className="path-list">{projectPaths.map(path => <div className="path-line" key={path}>
      {path === selected.primary_path && <strong>{t("主目录 ·", "Primary ·")} </strong>}<code>{path}</code>
    </div>)}</div><form className="path-add-form" onSubmit={addPath}><FolderPicker label={t("额外项目路径", "Additional paths")} name="path" paths={extraPaths} onChange={setExtraPaths} disabled={busy || !selected.enabled}/><div className="form-actions"><button className="button primary" disabled={busy || !selected.enabled}>{t("添加路径", "Add path")}</button></div></form></div>
    {selected.enabled && <CollaborationSettings key={projectId} projectId={projectId} paths={projectPaths}/>}
    <div className="settings-block" id="project-topics">
      <h3>{t("主题管理", "Topics")}</h3>
      <form className="inline-form" onSubmit={addTopic}>
        <input name="name" aria-label={t("新主题名称", "New topic name")} placeholder={t("例如：登录改造、发布验收", "For example: Login redesign")} maxLength={200} required/>
        <button className="button" disabled={busy || !selected.enabled}>{t("创建主题", "Create topic")}</button>
      </form>
      {selected.enabled && <>
        <section className="topic-review">
          <h4>{t("已确认主题", "Confirmed topics")}</h4>
          {confirmed.length ? confirmed.map(topic => <TopicRow key={topic.id} topic={topic} {...topicProps}/>) :
            <p className="muted">{t("暂无已确认主题。", "No confirmed topics.")}</p>}
        </section>
        <section className="topic-review">
          <h4>{t("候选主题", "Suggested topics")}</h4>
          {candidates.length ? candidates.map(topic => <TopicRow key={topic.id} topic={topic} {...topicProps}/>) :
            <p className="muted">{t("暂无需要确认的主题。", "No pending suggestions.")}</p>}
        </section>
      </>}
    </div>
    <div className="settings-block"><h3>{t("导出与备份", "Export & backup")}</h3><p>{t("项目导出供阅读与归档；数据库快照用于恢复，两个用途不同。", "Export a project to read or archive it. Use a database snapshot to restore data.")}</p><button className="button" disabled={busy || !selected.enabled} onClick={() => void run(download, t("项目导出已生成", "Project exported"))}>{t("导出项目 JSON", "Export project JSON")}</button><form className="inline-form" onSubmit={backup}><input name="path" aria-label={t("备份文件路径", "Backup path")} placeholder={t("新备份文件的完整路径（以 .sqlite3 结尾）", "Full path to a new .sqlite3 file")} required/><button className="button" disabled={busy}>{t("创建数据库备份", "Back up database")}</button></form></div></section>;
}
