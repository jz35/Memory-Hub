import {memo, useMemo, useLayoutEffect, useRef, useState, type ReactNode} from 'react';
import Markdown, {type Components} from 'react-markdown';
import gfm from 'remark-gfm';
import math from 'remark-math';
import katex from 'rehype-katex';
import highlight from 'highlight.js/lib/common';
import {dialogue} from './readerGroups';
import {Icon} from './Icon';
import {t} from '../i18n';
import type {Message} from '../api/types';

function Copy({text, compact = false}: {text: string; compact?: boolean}) {
  const [status, setStatus] = useState<'idle' | 'copied' | 'error'>('idle');
  const label = status === 'copied' ? t('已复制', 'Copied')
    : status === 'error' ? t('请手动复制', 'Copy manually')
    : t('复制', 'Copy');
  return <button type="button" className={'copy-btn' + (compact ? ' is-compact' : '') + (status === 'copied' ? ' is-done' : '')}
    aria-label={label} title={label}
    onClick={async () => {
      try {
        await navigator.clipboard.writeText(text);
        setStatus('copied');
      } catch {
        setStatus('error');
      }
      setTimeout(() => setStatus('idle'), 1800);
    }}>
    <Icon name={status === 'copied' ? 'check' : 'copy'}/>
    {(!compact || status !== 'idle') && <span>{label}</span>}
  </button>;
}

function CodeBlock({lang, text}: {lang: string; text: string}) {
  const [wrap, setWrap] = useState(false);
  return <div className="snippet">
    <div className="snippet-bar">
      <span className="snippet-lang">{lang || 'text'}</span>
      <div className="snippet-actions">
        <button type="button" className={'icon-button snippet-toggle' + (wrap ? ' is-active' : '')}
          aria-pressed={wrap} aria-label={t('自动换行', 'Wrap lines')} title={t('自动换行', 'Wrap lines')}
          onClick={() => setWrap(value => !value)}>
          <Icon name="wrapText"/>
        </button>
        <Copy text={text} compact/>
      </div>
    </div>
    <pre style={{whiteSpace: wrap ? 'pre-wrap' : 'pre'}}>
      {lang && text.length < 50000 && highlight.getLanguage(lang)
        ? <code dangerouslySetInnerHTML={{__html: highlight.highlight(text, {language: lang}).value}}/>
        : <code>{text}</code>}
    </pre>
  </div>;
}

const components: Components = {
  img: ({alt}) => <span>[{alt || t('图片', 'Image')}]</span>,
  a: ({href, children}) => href && /^https?:\/\//i.test(href)
    ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> : <span>{children}</span>,
  table: ({children}) => <div className="table-scroll"><table>{children}</table></div>,
  pre: ({node, children}) => {
    const code = node?.children[0];
    if (code?.type !== 'element' || code.tagName !== 'code') return <pre>{children}</pre>;
    const lang = /language-([\w+-]+)/.exec(String(code.properties.className))?.[1] || '';
    const text = code.children.map(child => child.type === 'text' ? child.value : '').join('');
    return <CodeBlock lang={lang} text={text}/>;
  },
};

export const MessageBody = memo(function MessageBody({text}: {text: string}) {
  return <>
    <div className="message-text">
      <Markdown skipHtml remarkPlugins={[gfm, math]}
        rehypePlugins={[[katex, {output: 'mathml', trust: false, maxExpand: 200, maxSize: 10}]]}
        components={components}>{text}</Markdown>
    </div>
    <div className="message-copy-row"><Copy text={text}/></div>
  </>;
});

export function ConversationReader({
  messages, renderMessage, scope, fontSize, outlineOpen, loading = false, hasMore = false,
}: {
  messages: Message[];
  renderMessage: (message: Message, index: number) => ReactNode;
  scope: string;
  fontSize?: number;
  outlineOpen?: boolean;
  loading?: boolean;
  hasMore?: boolean;
}) {
  const [query, search] = useState('');
  const [localOutline] = useState(() => localStorage.getItem('outline') !== 'off');
  const [active, mark] = useState(0);
  const list = useRef<HTMLDivElement>(null);
  const outline = outlineOpen ?? localOutline;
  const resolvedSize = fontSize ?? 16;
  const needle = query.toLowerCase();
  const items = useMemo(() => dialogue(messages), [messages]);
  const visible = items.filter(m => !needle || m.text.toLowerCase().includes(needle));
  const questions = visible.flatMap((m, index) => m.role === 'user' ? [{index, text: m.text}] : []);
  const activeQuestionIdx = Math.max(0, questions.findIndex(q => q.index === active));
  const key = 'reader-position:' + scope;
  const ready = messages.length > 0;

  useLayoutEffect(() => {
    const el = list.current!;
    if (!ready) return;
    el.scrollTop = query ? 0 : Number(localStorage.getItem(key));
    const track = () => {
      let index = 0;
      for (const item of el.querySelectorAll<HTMLElement>('[data-question]')) {
        if (item.offsetTop > el.scrollTop + 90) break;
        index = Number(item.dataset.question);
      }
      mark(index);
    };
    track();
    const onScroll = () => {
      track();
      if (!query) localStorage.setItem(key, String(el.scrollTop));
    };
    el.addEventListener('scroll', onScroll);
    return () => el.removeEventListener('scroll', onScroll);
  }, [key, ready, query]);

  const jumpToQuestion = (qIndex: number) => {
    const target = questions[qIndex];
    const el = list.current;
    if (!target || !el) return;
    const node = el.querySelectorAll<HTMLElement>('.reader-group')[target.index];
    if (!node) return;
    el.scrollTop = Math.max(0, node.offsetTop - 20);
    mark(target.index);
  };

  return <>
    <div className="reader-controls">
      <div className="reader-controls-inner">
        <label className="reader-search-box">
          <Icon name="search"/>
          <input aria-label={t('搜索已加载原文','Search loaded messages')}
            placeholder={t('搜索已加载原文','Search loaded messages')}
            value={query} onChange={e => search(e.target.value)}/>
          {query && <button type="button" className="icon-button clear-search" aria-label={t('清除搜索', 'Clear search')}
            onClick={() => search('')}><Icon name="close"/></button>}
        </label>
        {query && <span className="reader-match-count">{visible.length} {t('条匹配', 'matches')}</span>}
      </div>
    </div>
    <div className="reading">
      <div className="message-list" style={{['--body-size' as string]: `${resolvedSize}px`}} ref={list}>
        <div className="reader-sheet">
          {visible.map((message, index) => <section className="reader-group" key={message.id}
            data-question={message.role === 'user' ? index : undefined}>{renderMessage(message, index)}</section>)}
          {!visible.length && <p className="reader-no-match" role={loading ? 'status' : undefined}>
            {loading
              ? t('正在读取对话原文…', 'Loading transcript…')
              : query
                ? hasMore
                  ? t('已加载原文中没有匹配项，可继续读取。', 'No matches in loaded messages. Load more to search further.')
                  : t('没有匹配的对话内容。', 'No matching dialogue.')
                : t('这段会话只包含工具调用记录，没有可展示的对话正文。', 'This session only contains tool records and no dialogue text.')}
          </p>}
        </div>
      </div>
      {outline && !!questions.length && <aside className="outline" aria-label={t('对话目录', 'Outline')}>
        <div className="outline-head">
          <Icon name="listTree"/>
          <strong>{t('对话目录','Outline')}</strong>
          <small>{activeQuestionIdx + 1} / {questions.length}</small>
        </div>
        <div className="outline-items">
          {questions.map(({index, text}, n) => <button key={index} type="button"
            aria-current={active === index ? 'location' : undefined}
            onClick={() => jumpToQuestion(n)}>
            <small>{String(n + 1).padStart(2, '0')}</small>
            <span>{text.slice(0, 110)}</span>
          </button>)}
        </div>
        {questions.length > 1 && <div className="outline-arrows">
          <button type="button" className="icon-button" disabled={activeQuestionIdx <= 0}
            aria-label={t('上一轮提问', 'Previous prompt')} title={t('上一轮提问', 'Previous prompt')}
            onClick={() => jumpToQuestion(activeQuestionIdx - 1)}><Icon name="arrowUp"/></button>
          <button type="button" className="icon-button" disabled={activeQuestionIdx >= questions.length - 1}
            aria-label={t('下一轮提问', 'Next prompt')} title={t('下一轮提问', 'Next prompt')}
            onClick={() => jumpToQuestion(activeQuestionIdx + 1)}><Icon name="arrowDown"/></button>
        </div>}
      </aside>}
    </div>
  </>;
}
