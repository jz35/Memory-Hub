import {t} from '../../i18n';
import {useEffect, useState} from 'react';
import {getCollaborationRevision, readCollaborationEvidence} from '../../api/client';
import {specText, type Evidence} from './boardModel';

type Props = {item: Evidence; projectId:string; taskId:string};
type Content = {text:string; next:string|null; cleared?:boolean; truncated?:boolean};

export function EvidenceViewer({item, projectId, taskId}: Props) {
  const [content,setContent] = useState<Content>({text:item.text,next:null});
  const [cursor,setCursor] = useState<string|null>(null);
  const [retry,setRetry] = useState(0);
  const [loading,setLoading] = useState(false);
  const [failed,setFailed] = useState(false);
  const {remoteId,revision} = item;
  useEffect(() => {
    if (!remoteId && !revision) return;
    const controller = new AbortController();
    const {signal} = controller;
    setLoading(true);
    setFailed(false);
    async function load() {
      if (revision) {
        const result = await getCollaborationRevision(projectId,taskId,revision,signal);
        if (!signal.aborted) setContent({text:specText(result.spec),next:null});
      } else if (remoteId) {
        const page = await readCollaborationEvidence(projectId,taskId,remoteId,cursor,signal);
        if (signal.aborted) return;
        setContent(previous => ({
          text:page.cleared ? '' : (cursor ? previous.text : '') + page.text,
          next:page.next_cursor, cleared:!!page.cleared, truncated:!!page.truncated,
        }));
      }
    }
    void load().catch(() => {if (!signal.aborted) setFailed(true);})
      .finally(() => {if (!signal.aborted) setLoading(false);});
    return () => controller.abort();
  },[projectId,taskId,remoteId,revision,cursor,retry]);

  const text = remoteId || revision ? content.text : item.text;
  return <section className="cb-evidence" aria-label={t("证据详情", "Evidence details")} aria-busy={loading}>
    <h3>{item.title}</h3>
    <p>{item.source}</p>
    {content.cleared ? <p role="status">{t("证据正文已清理。", "Evidence content removed.")}</p> :
      <pre tabIndex={0} aria-label={t("证据原文", "Original evidence")}>{item.kind === 'diff' ?
        text.split('\n').map((line,index,lines) => <span key={index}
          className={line.startsWith('+') ? 'cb-add' : line.startsWith('-') ? 'cb-remove' : undefined}>
          {line}{index < lines.length-1 ? '\n' : ''}
        </span>) : text}</pre>}
    {content.truncated && <p>{t("采集时已截断，仅展示保存的部分。", "Truncated during capture. Only saved content is shown.")}</p>}
    {loading && <p role="status">{t("正在读取…", "Loading…")}</p>}
    {failed ? <p role="alert">{t("证据暂不可用。", "Evidence unavailable.")}<button className="button" onClick={() => setRetry(n=>n+1)}>{t("重试", "Retry")}</button></p> :
      content.next && <button className="button" disabled={loading} onClick={() => setCursor(content.next)}>{t("继续读取正文", "Load more content")}</button>}
  </section>;
}
