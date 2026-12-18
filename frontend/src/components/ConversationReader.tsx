import {memo, useMemo, useLayoutEffect, useRef, useState, type ReactNode} from 'react';
import Markdown, {type Components} from 'react-markdown';
import gfm from 'remark-gfm';
import math from 'remark-math';
import katex from 'rehype-katex';
import highlight from 'highlight.js/lib/common';
import {dialogue} from './readerGroups';
import {t} from '../i18n';
import type {Message} from '../api/types';

function Copy({text}: {text: string}) {
  const [status, setStatus] = useState('');
  return <button className="text-button" onClick={async () => {
    try {
      await navigator.clipboard.writeText(text);
      setStatus(t('已复制', 'Copied'));
    } catch {setStatus(t('请手动复制', 'Copy manually'));}
    setTimeout(() => setStatus(''), 1800);
  }}>{status || t('复制', 'Copy')}</button>;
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
    return <div className="snippet"><div><span>{lang || 'text'}</span><Copy text={text}/></div>
      <pre>{lang && text.length < 50000 && highlight.getLanguage(lang)
        ? <code dangerouslySetInnerHTML={{__html: highlight.highlight(text, {language: lang}).value}}/>
        : <code>{text}</code>}</pre></div>;
  },
};
export const MessageBody = memo(function MessageBody({text}: {text: string}) {
  return <><div className="message-text"><Markdown skipHtml remarkPlugins={[gfm, math]}
    rehypePlugins={[[katex, {output: 'mathml', trust: false, maxExpand: 200, maxSize: 10}]]}
    components={components}>{text}</Markdown></div><Copy text={text}/></>;
});

export function ConversationReader({messages, renderMessage, scope}: {
  messages: Message[]; renderMessage: (message: Message, index: number) => ReactNode; scope: string;
}) {
  const [query, search] = useState('');
  const [outline, toggle] = useState(localStorage.getItem('outline') !== 'off');
  const [size, resize] = useState(localStorage.getItem('reading-size') || 'normal');
  const [active, mark] = useState(0);
  const list = useRef<HTMLDivElement>(null);
  const needle = query.toLowerCase();
  const items = useMemo(() => dialogue(messages), [messages]);
  const visible = items.filter(m => !needle || m.text.toLowerCase().includes(needle));
  const questions = visible.flatMap((m, index) => m.role === 'user' ? [{index, text:m.text}] : []);
  const key = 'reader-position:' + scope;
  const ready = messages.length > 0;
  useLayoutEffect(() => {
    const el = list.current!;
    if (!ready) return;
    el.scrollTop = query ? 0 : Number(localStorage.getItem(key));
    const track = () => {
      let index = 0;
      for (const item of el.querySelectorAll<HTMLElement>('[data-question]')) {
        if (item.offsetTop > el.scrollTop + 65) break;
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
  return <>
    <div className="reader-controls">
      <input aria-label={t('搜索已加载原文','Search loaded messages')} placeholder={t('搜索已加载原文','Search loaded messages')}
        value={query} onChange={e => search(e.target.value)}/>
      {query && <span>{visible.length}</span>}
      <select aria-label={t('字号','Font size')} value={size} onChange={e => {
        resize(e.target.value); localStorage.setItem('reading-size',e.target.value);
      }}><option value="small">14 px</option><option value="normal">16 px</option><option value="large">18 px</option></select>
      <button className="button" aria-pressed={outline} onClick={() => {
        toggle(!outline); localStorage.setItem('outline', outline ? 'off' : 'on');
      }}>{t('对话目录','Outline')}</button>
    </div>
    <div className="reading">
      <div className={'message-list reading-' + size} ref={list}>
        {visible.map((message,index) => <section className="reader-group" key={message.id}
          data-question={message.role === 'user' ? index : undefined}>{renderMessage(message,index)}</section>)}
        {!visible.length && <p>{t('当前页没有匹配的对话，可继续读取。','No matching dialogue on this page. Load more messages.')}</p>}
      </div>
      {outline && !!questions.length && <aside className="outline"><strong>{t('对话目录','Outline')}</strong>
        {questions.map(({index,text},n) => <button key={index} aria-current={active===index?'location':undefined}
          onClick={() => {const el=list.current!; el.scrollTop=(el.children[index] as HTMLElement).offsetTop-16;mark(index);}}>
          <small>{n+1}</small><span>{text.slice(0,110)}</span></button>)}</aside>}
    </div>
  </>;
}
