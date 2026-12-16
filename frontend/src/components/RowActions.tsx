import {useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode} from 'react';
import {createPortal} from 'react-dom';

export type RowAction = {label: string; run: () => void; disabled?: boolean; danger?: boolean};

type MenuPosition = {left: number; top: number; opener: HTMLElement};

export function RowActions({label, actions, children, trigger}: {
  trigger?: boolean; label: string; actions: RowAction[]; children: ReactNode;
}) {
  const [position, setPosition] = useState<MenuPosition | null>(null);
  const menu = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const element = menu.current;
    if (!position || !element) return;
    element.style.left = `${Math.max(4, Math.min(position.left, window.innerWidth - element.offsetWidth - 4))}px`;
    element.style.top = `${Math.max(4, Math.min(position.top, window.innerHeight - element.offsetHeight - 4))}px`;
    (element.querySelector<HTMLButtonElement>('button:enabled') || element).focus();
  }, [position]);

  useEffect(() => {
    if (!position) return;
    const close = (event: Event) => {
      if (event.type === 'pointerdown' && event.target instanceof Node && menu.current?.contains(event.target)) return;
      setPosition(null);
    };
    document.addEventListener('pointerdown', close, true);
    window.addEventListener('resize', close);
    return () => {
      document.removeEventListener('pointerdown', close, true);
      window.removeEventListener('resize', close);
    };
  }, [position]);

  function openAt(opener: HTMLElement) {
    const rect = opener.getBoundingClientRect();
    setPosition({left: rect.left, top: rect.bottom + 3, opener});
  }

  function closeAndFocus() {
    position?.opener.focus();
    setPosition(null);
  }

  function navigate(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === 'Escape' || event.key === 'Tab') {
      if (event.key === 'Escape') event.preventDefault();
      event.stopPropagation();
      closeAndFocus();
      return;
    }
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button:enabled'));
    const current = items.indexOf(document.activeElement as HTMLButtonElement);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 :
      (current + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
    items[next]?.focus();
  }

  return <div className="row-actions" onContextMenu={event => {
    if (event.defaultPrevented || !(event.target instanceof Node) || !event.currentTarget.contains(event.target)) return;
    event.preventDefault();
    const opener = event.target instanceof Element ? event.target.closest('button') : null;
    const target = opener || event.currentTarget.querySelector('button');
    if (!target) return;
    if (!event.clientX && !event.clientY) openAt(target);
    else setPosition({left: event.clientX, top: event.clientY, opener: target});
  }} onKeyDown={event => {
    if (event.defaultPrevented || !(event.target instanceof HTMLElement) || !event.currentTarget.contains(event.target)) return;
    if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
      event.preventDefault();
      openAt(event.target);
    }
  }}>
    {children}
    {trigger && <button className="project-more" type="button" aria-haspopup="menu" aria-expanded={!!position}
      aria-label={label} onClick={event => openAt(event.currentTarget)}>···</button>}
    {position && createPortal(<div ref={menu} className="row-actions-menu" role="menu" aria-label={label} tabIndex={-1}
      onKeyDown={navigate}>
      {actions.map(action => <button key={action.label} type="button" role="menuitem" tabIndex={-1}
        disabled={action.disabled} className={action.danger ? 'danger' : undefined} onClick={() => {
          closeAndFocus();
          action.run();
        }}>{action.label}</button>)}
    </div>, document.body)}
  </div>;
}
