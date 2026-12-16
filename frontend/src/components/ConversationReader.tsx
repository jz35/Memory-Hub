import {t} from '../i18n';
import {useState, type ReactNode} from 'react';
import type {Message} from '../api/types';
import {groupReaderMessages} from './readerGroups';

type Props = {
  messages: Message[];
  renderMessage: (message: Message, index: number) => ReactNode;
};

export function ConversationReader({messages, renderMessage}: Props) {
  const [mode, setMode] = useState('dialogue');
  const [query, setQuery] = useState('');
  const [raw, setRaw] = useState(false);
  const [hit, setHit] = useState(0);
  const needle = query.toLowerCase();
  const visible = groupReaderMessages(messages, raw).filter(group =>
    (mode === 'all' || (mode === 'tools' ? group.toolCalls > 0 : group.toolCalls === 0))
    && (!needle || group.messages.some(message =>
      (message.text + ' ' + JSON.stringify(message.evidence)).toLowerCase().includes(needle))));
  const current = Math.min(hit, Math.max(0, visible.length - 1));

  const navigate = (delta: number) => {
    const next = (current + delta + visible.length) % visible.length;
    setHit(next);
    const result = document.getElementById('reader-result-' + next);
    const details = result?.querySelector<HTMLDetailsElement>(':scope > details');
    if (details) details.open = true;
    result?.scrollIntoView({block: 'nearest'});
  };

  return <>
    <div className="reader-controls">
      <select aria-label={t("消息类型", "Message type")} value={mode} onChange={event => {setMode(event.target.value); setHit(0);}}>
        <option value="all">{t("全部", "All")}</option>
        <option value="dialogue">{t("对话", "Chat")}</option>
        <option value="tools">{t("工具调用", "Tool calls")}</option>
      </select>
      <input aria-label={t("搜索已加载原文", "Search loaded messages")} placeholder={t("搜索已加载原文", "Search loaded messages")} value={query}
        onChange={event => {setQuery(event.target.value); setHit(0);}}/>
      <label className="checkbox">
        <input type="checkbox" checked={raw} onChange={event => {setRaw(event.target.checked); setHit(0);}}/>
        {t("完整原文", "Full transcript")}
      </label>
      {query && <>
        <span>{visible.length ? current + 1 : 0} / {visible.length}</span>
        <button className="button" disabled={!visible.length} onClick={() => navigate(-1)}>{t("上一处", "Previous")}</button>
        <button className="button" disabled={!visible.length} onClick={() => navigate(1)}>{t("下一处", "Next")}</button>
      </>}
    </div>
    <div className="message-list">
      {visible.map(({messages, toolCalls}, index) => {
        const first = messages[0];
        const content = messages.map(renderMessage);
        return <section id={'reader-result-' + index} key={first.id + ':' + (first.text_offset || 0)}
          className="reader-group">
          {!raw && (toolCalls > 0 || first.text.length > 800) ? <details>
            <summary>{toolCalls > 0 ? <strong>{t("执行了", "Ran")} {toolCalls} {t("个工具调用", " tool calls")}</strong> :
              <><strong>{first.role === 'user' ? t("你", "You") : t("回答", "Reply")}</strong>
                <span>{first.text.slice(0, 180)}…</span><small>{t("展开长消息", "Expand message")}</small></>}
            </summary>
            {content}
          </details> : content}
        </section>;
      })}
      {!visible.length && <p className="muted">{t("已加载的消息中没有匹配项。可调整筛选，或继续读取原文。", "No matches in loaded messages. Adjust filters or load more.")}</p>}
    </div>
  </>;
}
