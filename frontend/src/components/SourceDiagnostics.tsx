import {t} from '../i18n';
import {useEffect, useState} from 'react';
import {api, date, params} from '../api/client';
import {sessionToolLabels, type Project, type SourceDiagnostic} from '../api/types';

const issueLabels: Record<string, string> = {
  source_missing: t("来源暂不可用", "Source unavailable"),
  file_missing: t("日志文件暂不可用", "Log unavailable"),
  directory_replaced: t("来源目录已被替换", "Source folder replaced"),
  source_boundary: t("来源授权目录发生变化", "Authorized folder changed"),
  oversized_record: t("会话记录有缺口", "Missing chat records"),
  invalid_transcript: t("会话日志需要检查", "Check chat logs"),
};
const statusLabels: Record<string, string> = {
  error: t("采集失败", "Import failed"), unavailable: t("来源暂不可用", "Source unavailable"), warning: t("采集告警", "Import warning"), quarantined: t("来源需要检查", "Check source"),
};

export function SourceDiagnostics({sources, projects, projectId}:
  {sources: SourceDiagnostic[]; projects: Project[]; projectId?: string}) {
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<{sources: SourceDiagnostic[]; has_more: boolean}>();
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    const query = params({offset, limit: 25, project_id: projectId || ''});
    api<{sources: SourceDiagnostic[]; has_more: boolean}>('diagnostics?' + query, undefined, controller.signal)
      .then(result => {
        if (controller.signal.aborted) return;
        setPage(result);
        setError('');
      }).catch(reason => {if (!controller.signal.aborted) setError(String(reason));});
    return () => controller.abort();
  }, [offset, projectId, sources]);
  const visible = page?.sources ?? [];
  if (!visible.length && projectId && !offset && !error) return null;

  return <section className="settings-block source-diagnostics" aria-label={t("采集诊断", "Import diagnostics")}>
    <h3>{t("采集诊断", "Import diagnostics")}</h3>
    {error && <p role="alert">{error}</p>}
    {!!offset && <button className="button" onClick={() => setOffset(offset - 25)}>{t("上一页", "Previous")}</button>}
    {page?.has_more && <button className="button" onClick={() => setOffset(offset + 25)}>{t("下一页", "Next")}</button>}
    {page && !error && !visible.length && <p className="muted">{t("暂无采集告警。", "No import warnings.")}</p>}
    {visible.map(item => {
      const owners = projects.filter(project => item.project_ids?.includes(project.id)).map(project => project.name);
      const title = (item.code && issueLabels[item.code]) || statusLabels[item.status];
      return <article key={item.source_id} className="source-diagnostic">
        <strong>{title}</strong>
        <code>{item.path || item.source_id}</code>
        <small>{sessionToolLabels[item.tool || ''] || item.tool || t("通用来源", "Generic source")} · {date(item.updated_at)}
          {!projectId && <> · {owners.length ? owners.join('、') : t("共享来源或归属未确认", "Shared or unconfirmed source")}</>}
        </small>
        <p>{item.detail}</p>
        {!!item.skipped_count && <p>{t("已跳过", "Skipped")} {item.skipped_count} {t("条", " records")}{item.code === 'oversized_record' ? t("超长记录", "Oversized entries") : t("无法解析的记录", "Unreadable entries")}。
          {!!item.skipped_offsets?.length && <> {t("最近的起始字节位置", "Latest start offset")} {item.skipped_offsets.join('、')}。</>}
        </p>}
        {!!item.uncertain_count && <p>{t("还有", "Another")} {item.uncertain_count} {t("条消息因无法确认会话或项目归属而未导入。", " messages could not be assigned to a chat or project.")}</p>}
      </article>;
    })}
  </section>;
}
