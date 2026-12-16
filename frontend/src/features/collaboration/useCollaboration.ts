import {useCallback, useEffect, useRef, useState} from 'react';
import {getCollaborationTask, listCollaborationTasks, readCollaborationEvents} from '../../api/client';
import type {CollaborationEvent} from '../../api/types';
import {mergeEvents, taskKey, toDetail, toTask, type Filter, type Task} from './boardModel';

type Snapshot<T> = {key:string; data?:T; failed:boolean};

// A single request chain per scope. Cleanup also fences late replies from a previous scope.
function usePolling<T>(key:string, read:(signal:AbortSignal) => Promise<T>, delay=0, enabled=true) {
  const [snapshot,setSnapshot] = useState<Snapshot<T>>();
  const [version,setVersion] = useState(0);
  const refresh = useCallback(() => setVersion(n => n+1), []);
  useEffect(() => {
    if (!enabled) return;
    let timer:number | undefined;
    let controller:AbortController | undefined;
    let backoff = 2000;
    function stop() {
      clearTimeout(timer);
      controller?.abort();
    }
    async function poll() {
      if (document.hidden) return;
      controller = new AbortController();
      const {signal} = controller;
      try {
        const data = await read(signal);
        if (signal.aborted) return;
        setSnapshot({key,data,failed:false});
        backoff = 2000;
      } catch {
        if (signal.aborted) return;
        setSnapshot({key,failed:true});
        backoff = Math.min(30000,backoff*2);
      }
      timer = window.setTimeout(poll,backoff);
    }
    function visibility() {
      stop();
      if (!document.hidden) void poll();
    }
    timer = window.setTimeout(poll,delay);
    document.addEventListener('visibilitychange',visibility);
    return () => {stop(); document.removeEventListener('visibilitychange',visibility);};
  }, [key,read,delay,version,enabled]);
  return {refresh, data:snapshot?.key === key ? snapshot.data : undefined,
    failed:snapshot?.key === key && snapshot.failed};
}

export function useCollaboration(projects: readonly {id:string; name:string}[], projectId:string,
  view:Filter, query:string, enabled:boolean) {
  const scope = JSON.stringify(projects.filter(p => !projectId || p.id === projectId).map(p => [p.id,p.name]));
  const term = query.trim().replace(/^#/, '');
  const key = JSON.stringify([scope,view,term]);
  const [depth,setDepth] = useState({key,pages:1});
  const pages = depth.key === key ? depth.pages : 1;
  const read = useCallback(async (signal:AbortSignal) => {
    const queue: [string,string][] = JSON.parse(scope);
    const rows = new Map<string,Task>();
    const errors:string[] = [];
    let more = false;
    async function loadProject() {
      while (queue.length && !signal.aborted) {
        const [id,name] = queue.shift()!;
        let cursor:string|null = null;
        try {
          for (let i=0;i<pages;i++) {
            const page = await listCollaborationTasks(id,view,term,cursor,signal);
            for (const row of page.items) {
              const task = toTask(row,id,name);
              rows.set(taskKey(task),task);
            }
            cursor = page.next_cursor;
            if (!cursor) break;
          }
          if (cursor) more = true;
        } catch {
          if (!signal.aborted) errors.push(name);
        }
      }
    }
    await Promise.all(Array.from({length:Math.min(queue.length,4)},loadProject));
    if (errors.length && !rows.size) throw new Error('读取任务失败');
    return {items:[...rows.values()].sort((a,b) => (b.updatedAt ?? '').localeCompare(a.updatedAt ?? '') || taskKey(a).localeCompare(taskKey(b))),more,errors};
  },[scope,view,term,pages]);
  const result = usePolling(key,read,term ? 220 : 0,enabled);
  return {...result, loadMore:() => setDepth({key,pages:pages+1})};
}

export function useTask(projectId:string, id:string, project:string) {
  const events = useRef<CollaborationEvent[]>([]);
  const read = useCallback(async (signal:AbortSignal) => {
    const detail = await getCollaborationTask(projectId,id,signal);
    let next = events.current;
    while ((next.at(-1)?.seq ?? 0) < detail.last_seq) {
      const after = next.at(-1)?.seq ?? 0;
      const page = await readCollaborationEvents(projectId,id,after,signal);
      if (signal.aborted) throw signal.reason;
      next = mergeEvents(next,page.items,id);
      if (page.next_seq <= after || next.at(-1)?.seq !== page.next_seq ||
          (!page.has_more && page.next_seq < detail.last_seq)) throw new Error('事件缺失');
    }
    if (!signal.aborted) events.current = next;
    return toDetail(detail,project,next);
  },[projectId,id,project]);
  return usePolling(JSON.stringify([projectId,id]),read);
}
