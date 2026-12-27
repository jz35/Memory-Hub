import {t} from './i18n';
import {sessionToolLabels} from './api/types';
import {scanProgress} from './components/scanProgress';
import {BrandMark, Wordmark} from './components/Brand';
import {useCallback, useEffect, useLayoutEffect, useRef, useState} from 'react';
import {version as appVersion} from '../package.json';
import {api, date, params, setCsrf} from './api/client';
import type {AppearanceTheme, ArchiveFilter, AutoOnboardingResult, AutoOnboardingState, BuiltInAgent, Conversation,
  ConversationPage, HubState, Installation, Message, Preview, Project, Topic, TopicPage} from './api/types';
import {AgentIcon} from './components/AgentIcon';
import {Icon} from './components/Icon';
import {RenameDialog} from './components/RenameDialog';
import {RowActions} from './components/RowActions';
import {CollaborationBoard} from './features/collaboration/CollaborationBoard';
import {ConversationPane} from './features/conversations/ConversationPane';
import {CreateProjectDialog} from './features/projects/CreateProjectDialog';
import {GlobalSettings} from './features/projects/GlobalSettings';
import {ProjectSettings} from './features/projects/ProjectSettings';
import {Preferences} from './components/Preferences';
import {useLanguage} from './i18n';
import {ProjectHandoffs} from './features/projects/ProjectHandoffs';
import {ToolsPage} from './features/projects/ToolsPage';
import {SyncSettings} from './features/sync/SyncSettings';
import {useGeneration, useListGeneration} from './hooks/useGeneration';

function appearance(value: unknown): AppearanceTheme {
  return value === 'dark' || value === 'system' ? value : 'light';
}

function initialFontSize(): number {
  const stored = Number(localStorage.getItem('reading-size-px'));
  if (Number.isFinite(stored) && stored >= 14 && stored <= 22) return Math.round(stored);
  const legacy = localStorage.getItem('reading-size');
  if (legacy === 'small') return 14;
  if (legacy === 'large') return 18;
  return 16;
}

export function App() {
  const [auth, setAuth] = useState<'loading' | 'ready' | 'locked'>('loading');
  const [index, setIndex] = useState<Pick<Project, 'id' | 'name' | 'archived'>[]>([]);
  const previousQuery = useRef('');
  const [hub, setHub] = useState<HubState | null>(null);
  const [theme, setTheme] = useState<AppearanceTheme>(() => appearance(document.documentElement.dataset.theme));
  const [savingTheme, setSavingTheme] = useState(false);
  const [projectId, setProjectId] = useState('');
  const [autoOnboarding, setAutoOnboarding] = useState<Record<string, AutoOnboardingState>>({});
  const detectingAgents = useRef(new Set<string>());
  const [showArchivedProjects, setShowArchivedProjects] = useState(false);
  const [preferences, setPreferences] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [fontSize, setFontSize] = useState<number>(initialFontSize);
  const [outlineOpen, setOutlineOpen] = useState<boolean>(() => localStorage.getItem('outline') !== 'off');
  const pendingFocusImport = useRef(false);
  const {language, changeLanguage} = useLanguage();
  const pendingSource = useRef<{projectId:string; conversation:Conversation} | null>(null);
  const [section, setSection] = useState('conversations');
  const scanning = hub?.discovery.filter(source => source.enabled && source.counts.pending).length || 0;
  const [query, setQuery] = useState('');
  const [tool, setTool] = useState('');
  const [device, setDevice] = useState('');
  const [topic, setTopic] = useState('');
  const [includeSubagents, setIncludeSubagents] = useState(false);
  const [archiveFilter, setArchiveFilter] = useState<ArchiveFilter>('active');
  const [topics, setTopics] = useState<Topic[]>([]);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [snapshot, setSnapshot] = useState(0);
  const [archiveVersion, setArchiveVersion] = useState(0);
  const [pinVersion, setPinVersion] = useState(0);
  const list = useListGeneration();
  const readerSession = useGeneration();
  const readerAppend = useGeneration();
  const readerScopeRef = useRef('');
  const loadedPagesRef = useRef(0);
  const desiredPagesRef = useRef(1);
  const loadingMoreRef = useRef(false);
  const [session, setSession] = useState<Conversation | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [create, setCreate] = useState(false);
  const [projectPath, setProjectPath] = useState('');
  const [projectName, setProjectName] = useState('');
  const [renameProject, setRenameProject] = useState<Project | null>(null);
  const [extraPaths, setExtraPaths] = useState<string[]>([]);
  const createDialog = useRef<HTMLElement>(null);
  const createOpener = useRef<HTMLElement | null>(null);
  const openCreate = () => {
    createOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setProjectPath(''); setProjectName('');
    setCreate(true);
  };
  const [projectsOpen, showProjects] = useState(false);
  const [projectQuery, searchProjects] = useState('');
  const [chatHost, setChatHost] = useState<HTMLDivElement | null>(null);
  const [pending, setPending] = useState(new Set<string>());
  const running = useRef(new Set<string>());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [linkedTopic, setLinkedTopic] = useState<{projectId: string; topic: Topic} | null>(null);
  const [revision, setRevision] = useState(0);
  const [readerRevision, setReaderRevision] = useState(0);
  const [cursorRoot, setCursorRoot] = useState('');
  const cursorProject = useRef('');
  const selected = hub?.projects.find(project => project.id === projectId);
  const agentLabels = Object.fromEntries((hub?.discovery ?? [])
    .filter(source => source.project_id === projectId && source.name)
    .map(source => [source.tool, source.name!]));
  const activeProjects = hub?.projects.filter(project => !project.archived) || [];
  const archivedProjects = hub?.projects.filter(project => project.archived) || [];
  const deviceName = (id: string) => hub?.device_names?.[id] || `${t('未命名设备 · ', 'Unnamed device · ')}${id.slice(0, 8)}`;
  const selectProjectPath = (paths: string[]) => {
    const path = paths[0] || '';
    const basename = (value: string) => value.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || '';
    setProjectPath(path);
    setProjectName(name => !name || name === basename(projectPath) ? basename(path) : name);
  };
  const cursorChoices = selected?.cursor_candidates ?? [];
  const recommendedCursor = cursorChoices.find(candidate => candidate.exists && candidate.label === '这个项目目录')?.path
    || cursorChoices.find(candidate => candidate.exists)?.path || '';

  const stateGeneration = useRef(0);
  const refresh = async () => {
    const generation = ++stateGeneration.current;
    const current = await api<HubState>('state');
    if (generation !== stateGeneration.current) return;
    setHub(current);
    setProjectId(id => current.projects.some(project => project.id === id)
      ? id : current.projects.find(project => !project.archived)?.id || '');
  };
  const detectAgents = async (id: string, only?: BuiltInAgent) => {
    if (detectingAgents.current.has(id)) return;
    detectingAgents.current.add(id);
    setAutoOnboarding(current => ({...current, [id]: {
      pending: true, error: '', sources: current[id]?.sources ?? [],
    }}));
    let detected: AutoOnboardingResult['sources'] = [];
    let failure = '';
    try {
      const result = await api<AutoOnboardingResult>('project-discovery', {
        operation: 'auto', project_id: id, tools: only ? [only] : undefined,
      });
      detected = result.sources;
      await refresh();
    } catch (reason) {
      failure = reason instanceof Error ? reason.message : t("无法检测 Agent 来源。", "Could not detect agent sources.");
    } finally {
      detectingAgents.current.delete(id);
      setAutoOnboarding(current => {
        const sourceByTool = new Map((current[id]?.sources ?? []).map(source => [source.tool, source]));
        for (const source of detected) sourceByTool.set(source.tool, source);
        return {...current, [id]: {pending: false, error: failure, sources: [...sourceByTool.values()]}};
      });
    }
  };
  const run = async (action: () => Promise<void>, message = '', keepReader = false) => {
    setBusy(true); setError(''); setNotice(''); setLinkedTopic(null);
    try {
      await action(); if (message) setNotice(message); await refresh(); setRevision(value => value + 1);
      if (!keepReader) setReaderRevision(value => value + 1);
    }
    catch (reason) {setError(reason instanceof Error ? reason.message : String(reason));}
    finally {setBusy(false);}
  };
  const operate = async (key: string, action: () => Promise<void>, message = '') => {
    if (running.current.has(key)) return;
    running.current.add(key);
    setPending(new Set(running.current));
    setError(''); setNotice('');
    try {
      await action();
      if (message) setNotice(message);
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      running.current.delete(key);
      setPending(new Set(running.current));
    }
  };
  const act = (body: unknown) => api<Record<string, unknown>>('action', body);
  const changeFontSize = useCallback((next: number) => {
    const clamped = Math.max(14, Math.min(22, Math.round(next)));
    setFontSize(clamped);
    localStorage.setItem('reading-size-px', String(clamped));
  }, []);
  const toggleOutline = useCallback((next?: boolean) => {
    setOutlineOpen(current => {
      const value = typeof next === 'boolean' ? next : !current;
      localStorage.setItem('outline', value ? 'on' : 'off');
      return value;
    });
  }, []);
  const openAddAgent = () => {
    if (!selected) return;
    pendingFocusImport.current = true;
    setSection('tools');
  };
  useEffect(() => {
    if (section !== 'tools' || !pendingFocusImport.current) return;
    pendingFocusImport.current = false;
    const frame = requestAnimationFrame(() => {
      const area = document.querySelector<HTMLTextAreaElement>('.agent-source-import form textarea');
      area?.scrollIntoView({behavior: 'smooth', block: 'center'});
      area?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [section, projectId]);
  const changeTheme = async (next: AppearanceTheme) => {
    if (savingTheme || next === theme) return;
    const previous = theme;
    setTheme(next);
    setSavingTheme(true);
    setError('');
    try {
      await act({action: 'appearance_settings', ui_theme: next});
    } catch (reason) {
      setTheme(previous);
      setError(`${t('外观设置保存失败：', 'Could not save appearance: ')}${reason instanceof Error ? reason.message : String(reason)}`);
    } finally {
      setSavingTheme(false);
    }
  };
  const resetFilters = () => {
    setTopic(''); setQuery(''); setTool(''); setDevice(''); setIncludeSubagents(false); setArchiveFilter('active');
  };
  const chooseProject = (id: string) => {
    showProjects(false); searchProjects('');
    setProjectId(id); setSession(null); setMessages([]);
    if (id !== projectId) setConversations([]);
    if (id !== projectId) setTopics([]);
    setPreview(null); setLinkedTopic(null); resetFilters(); setSection('conversations');
  };
  const openTopic = (id: string) => {
    resetFilters(); setTopic(id); setSession(null); setSection('conversations');
    if (id !== topic) setConversations([]);
  };
  const openConversation = (conversation: Conversation) => {
    resetFilters(); setSession(conversation); setSection('conversations');
  };
  const openSource = (id:string, conversation:Conversation) => {
    if (id !== projectId) {
      pendingSource.current = {projectId:id,conversation};
      setProjectId(id);
      setTopics([]);
    }
    openConversation(conversation);
    if (conversation.archived) setArchiveFilter('archived');
    if (conversation.kind !== 'main') setIncludeSubagents(true);
  };
  const changeProjectArchive = (project: Project) => {
    const archived = !project.archived;
    void run(async () => {
      await act({action: 'project_archive', project_id: project.id, archived});
      if (archived && projectId === project.id) chooseProject(activeProjects.find(item => item.id !== project.id)?.id || '');
    }, archived ? t("项目已归档", "Project archived") : t("项目已恢复到我的项目", "Project restored to My projects"), true);
  };
  const changeProjectPause = (project: Project) => void run(async () => {
    await act({action: project.enabled ? 'pause' : 'resume', project_id: project.id});
  }, project.enabled ? t("项目已暂停", "Project paused") : t("项目已恢复", "Project resumed"), true);
  const changeProjectPin = (project: Project) => void run(async () => {
    await act({action: 'project_pin', project_id: project.id, pinned: !project.pinned});
  }, project.pinned ? t("已取消项目置顶", "Project unpinned") : t("项目已置顶", "Project pinned"), true);
  const refreshConversationList = useCallback(() => setRevision(value => value + 1), []);
  const linkTopic = (topicId: string, messageId: string) => void run(async () => {
    const result = await act({action: 'topic_link', project_id: projectId, topic_id: topicId, message_ids: [messageId]});
    setLinkedTopic({projectId, topic: result.topic as Topic});
  });

  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
  }, [theme]);
  useEffect(() => {void (async () => {
    try {
      const hash = new URLSearchParams(location.hash.slice(1));
      const ticket = hash.get('ticket');
      history.replaceState(null, '', location.pathname);
      const result = await api<{csrf: string}>('session', ticket ? {ticket} : undefined);
      setCsrf(result.csrf);
      const startup = await api<{projects: typeof index; ui_theme: AppearanceTheme}>('bootstrap');
      setTheme(appearance(startup.ui_theme));
      setIndex(startup.projects);
      setProjectId(startup.projects.find(project => !project.archived)?.id || '');
      setAuth('ready');
      await refresh();
    } catch (reason) {setAuth('locked'); setError(reason instanceof Error ? reason.message : String(reason));}
  })();}, []);
  useEffect(() => {
    if (auth !== 'ready' || !hub) return;
    const delay = section === 'tasks' || section === 'tools' || scanning ? 3500 : 15000;
    let cancelled = false;
    const poll = async () => {
      await refresh().catch(reason => setError(reason.message));
      if (!cancelled) timer = window.setTimeout(poll, delay);
    };
    let timer = window.setTimeout(poll, delay);
    return () => {cancelled = true; clearTimeout(timer);};
  }, [auth, !!hub, section, scanning]);
  useEffect(() => {
    const target = pendingSource.current;
    pendingSource.current = null;
    setSession(target?.projectId === projectId && selected?.enabled ? target.conversation : null);
    setMessages([]); setCursor(null);
  }, [projectId, selected?.enabled, readerRevision]);
  useEffect(() => {
    list.reset();
    if (!projectId || !selected?.enabled || section !== 'conversations') {setConversations([]); return;}
    let active = true;
    const typing = query !== previousQuery.current && query.length > 0;
    previousQuery.current = query;
    const timer = setTimeout(() => {
      void api<ConversationPage>('conversations?' + params({
        project_id: projectId, query, tool, device_id: device, topic_id: topic,
        include_subagents: includeSubagents ? 'true' : '', archive_filter: archiveFilter,
      })).then(result => {
        if (active) {
          setConversations(result.items); setNextOffset(result.next_offset);
          setSnapshot(result.snapshot); setArchiveVersion(result.archive_version); setPinVersion(result.pin_version);
          list.accept();
        }
      }).catch(reason => {if (active) setError(reason.message);});
    }, typing ? 220 : 0);
    return () => {active = false; list.bump(); clearTimeout(timer);};
  }, [projectId, selected?.enabled, section, query, tool, device, topic, includeSubagents,
    archiveFilter, revision, selected?.content_version, selected?.pin_version]);
  useEffect(() => {
    if (!projectId || !selected?.enabled) return;
    let active = true;
    void (async () => {
      let cursor = '';
      const items: Topic[] = [];
      try {
        do {
          const page = await api<TopicPage>('topics?' + params({project_id: projectId, cursor}));
          if (!active) return;
          items.push(...page.items);
          cursor = page.next_cursor || '';
        } while (cursor);
        setTopics(items);
      } catch (reason) {
        if (active) setError(reason instanceof Error ? reason.message : String(reason));
      }
    })();
    return () => {active = false;};
  }, [projectId, selected?.enabled, revision, selected?.content_version]);
  useEffect(() => {
    const scope = session ? projectId + ':' + session.id : '';
    const scopeChanged = scope !== readerScopeRef.current;
    if (scopeChanged) {
      readerScopeRef.current = scope;
      readerSession.bump();
      readerAppend.bump();
      loadedPagesRef.current = 0;
      loadingMoreRef.current = false;
      setLoadingMore(false);
      setMessages([]);
      setCursor(null);
    }
    if (!session) {
      setLoadingMessages(false);
      return;
    }
    let active = true;
    const sessionToken = readerSession.token();
    const pagesKey = 'reader-pages:' + scope;
    const storedPages = Math.max(1, Math.min(Number(localStorage.getItem(pagesKey)) || 1, 200));
    if (scopeChanged) {
      desiredPagesRef.current = storedPages;
      setLoadingMessages(true);
    } else {
      desiredPagesRef.current = Math.max(desiredPagesRef.current, loadedPagesRef.current, storedPages);
    }
    const load = async () => {
      const request = (nextCursor: string) => api<{items: Message[]; next_cursor: string | null; archived: boolean}>(
        'messages?' + params({
          project_id: projectId,
          session_id: session.id,
          roles: 'user,assistant',
          ...(nextCursor ? {cursor: nextCursor} : {}),
        }));
      const result = await request('');
      let pagesLoaded = 1;
      while (active && readerSession.matches(sessionToken) && pagesLoaded < desiredPagesRef.current && result.next_cursor) {
        const next = await request(result.next_cursor);
        result.items.push(...next.items);
        result.next_cursor = next.next_cursor;
        pagesLoaded += 1;
      }
      return {...result, pagesLoaded};
    };
    void load().then(result => {
      if (active && readerSession.matches(sessionToken)) {
        readerAppend.bump();
        loadingMoreRef.current = false;
        setLoadingMore(false);
        loadedPagesRef.current = result.pagesLoaded;
        if (!result.next_cursor) {
          desiredPagesRef.current = result.pagesLoaded;
          if (result.pagesLoaded < storedPages) localStorage.setItem(pagesKey, String(result.pagesLoaded));
        } else {
          desiredPagesRef.current = Math.max(desiredPagesRef.current, result.pagesLoaded);
          if (result.pagesLoaded > storedPages) localStorage.setItem(pagesKey, String(result.pagesLoaded));
        }
        setMessages(result.items);
        setCursor(result.next_cursor);
        setLoadingMessages(false);
        setSession(current => current?.id === session.id && current.archived !== result.archived
          ? {...current, archived: result.archived} : current);
      }
    }).catch(reason => {
      if (active && readerSession.matches(sessionToken)) {
        setLoadingMessages(false);
        setError(reason instanceof Error ? reason.message : String(reason));
      }
    });
    return () => {active = false;};
  }, [session?.id, projectId, selected?.content_version]);
  useEffect(() => {
    if (cursorProject.current !== projectId) {
      cursorProject.current = projectId;
      setCursorRoot(recommendedCursor);
      return;
    }
    setCursorRoot(current => current || recommendedCursor);
  }, [projectId, recommendedCursor]);

  useEffect(() => {
    if (!create) return;
    const opener = createOpener.current;
    const dialog = createDialog.current;
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {event.preventDefault(); setCreate(false);}
      if (event.key !== 'Tab' || !dialog) return;
      const controls = Array.from(dialog.querySelectorAll<HTMLElement>('button:not(:disabled), input, select, textarea, [tabindex="0"]'));
      const first = controls[0], last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) {event.preventDefault(); last?.focus();}
      else if (!event.shiftKey && document.activeElement === last) {event.preventDefault(); first?.focus();}
    };
    document.addEventListener('keydown', handleKey);
    return () => {document.removeEventListener('keydown', handleKey); opener?.focus();};
  }, [create]);

  const moreSessions = async () => {
    const generation = list.token();
    if (list.accepted !== generation) return;
    setBusy(true); setError('');
    try {
      const result = await api<ConversationPage>('conversations?' + params({
        project_id: projectId, query, tool, device_id: device, topic_id: topic, offset: nextOffset!, snapshot,
        include_subagents: includeSubagents ? 'true' : '', archive_filter: archiveFilter,
        archive_version: archiveVersion, pin_version: pinVersion,
      }));
      if (list.matches(generation)) {
        if (result.archive_changed || result.pin_changed) refreshConversationList();
        else {setConversations(items => [...items, ...result.items]); setNextOffset(result.next_offset);}
      }
    } catch (reason) {if (list.matches(generation)) setError(String(reason));}
    finally {setBusy(false);}
  };
  const moreMessages = async () => {
    if (!session || !cursor || loadingMoreRef.current) return;
    const sessionToken = readerSession.token();
    const appendToken = readerAppend.token();
    const targetProjectId = projectId;
    const targetSessionId = session.id;
    const pagesKey = 'reader-pages:' + targetProjectId + ':' + targetSessionId;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    setError('');
    desiredPagesRef.current = Math.max(desiredPagesRef.current, loadedPagesRef.current) + 1;
    try {
      const result = await api<{items: Message[]; next_cursor: string | null}>('messages?' + params({
        project_id: targetProjectId,
        session_id: targetSessionId,
        roles: 'user,assistant',
        cursor,
      }));
      if (readerSession.matches(sessionToken) && readerAppend.matches(appendToken)) {
        const nextPages = loadedPagesRef.current + 1;
        loadedPagesRef.current = nextPages;
        desiredPagesRef.current = Math.max(desiredPagesRef.current, nextPages);
        localStorage.setItem(pagesKey, String(nextPages));
        setMessages(items => [...items, ...result.items]);
        setCursor(result.next_cursor);
      }
    } catch (reason) {
      if (readerSession.matches(sessionToken) && readerAppend.matches(appendToken)) {
        desiredPagesRef.current = Math.max(1, loadedPagesRef.current);
        setError(reason instanceof Error ? reason.message : String(reason));
      }
    } finally {
      if (readerSession.matches(sessionToken) && readerAppend.matches(appendToken)) {
        loadingMoreRef.current = false;
        setLoadingMore(false);
      }
    }
  };
  const download = async () => {
    const data = await act({action: 'export', project_id: projectId});
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: 'application/json'}));
    const anchor = document.createElement('a'); anchor.href = url; anchor.download = 'memory-hub-project.json'; anchor.click(); URL.revokeObjectURL(url);
  };
  const renderPreview = (plan: Preview, clear: () => void) => <div className="preview-panel">
    <h3>{t("检查将写入的配置", "Review configuration changes")}</h3>
    <p>{t("目标目录", "Target folder")} <code>{plan.root}</code></p>
    {plan.files.map(file => <details key={file.path}><summary>{file.path} <span>{file.changed ? t("将更新", "Will update") : t("无需改动", "No changes needed")}</span></summary><pre>{file.content}</pre></details>)}
    <p className="muted">{plan.note}</p>
    <button className="button primary" disabled={busy} onClick={() => void run(async () => {
      await api('integration', {operation: 'apply', id: plan.id});
      clear();
    }, t("已写入配置，请重新打开客户端并新建对话验证召回", "Configuration saved. Restart the client and open a new chat to verify recall."))}>{t("应用接入配置", "Apply configuration")}</button>
    <button className="button subtle" onClick={clear}>{t("取消", "Cancel")}</button>
  </div>;
  const previewPanel = preview && renderPreview(preview, () => setPreview(null));
  const installationRow = (installation: Installation) => <div className="source-row" key={installation.journal_id}><span className="tool-badge">{installation.tool}</span><div><strong>{installation.status === 'applied' ? t("配置已写入", "Configuration saved") : installation.status === 'restored' ? t("已恢复原配置", "Original configuration restored") : installation.status}</strong><small>{installation.root}</small></div>{installation.status === 'applied' && <button className="button subtle" disabled={busy} onClick={() => {if (window.confirm(t("恢复这次接入前的配置？用户后来修改过的文件会被保护。", "Restore the previous configuration? Files edited since setup will be protected."))) void run(async () => {await api('integration', {operation: 'restore', id: installation.journal_id});}, t("原配置已恢复", "Configuration restored"));}}>{t("恢复接入前配置", "Restore previous configuration")}</button>}</div>;
  const projectButton = (project: Project) => {
    const current = projectId === project.id;
    return <RowActions trigger key={project.id} label={`${t('项目操作 · ', 'Project actions · ')}${project.name}`} actions={[
      {label: t("重命名", "Rename"), disabled: busy, run: () => setRenameProject(project)},
      {label: project.pinned ? t("取消置顶", "Unpin") : t("置顶", "Pin"), disabled: busy, run: () => changeProjectPin(project)},
      {label: t("工具接入", "Tools"), run: () => {chooseProject(project.id); setSection('tools');}},
      {label: t("项目设置", "Project settings"), run: () => {chooseProject(project.id); setSection('settings');}},
      {label: project.enabled ? t("暂停", "Pause") : t("恢复项目", "Resume project"), disabled: busy, run: () => changeProjectPause(project)},
      {label: project.archived ? t("取消归档", "Unarchive") : t("归档", "Archive"), disabled: busy, run: () => changeProjectArchive(project)},
    ]}><button aria-current={current ? 'true' : undefined}
      className={'project-item' + (current ? ' active' : '')} onClick={() => {chooseProject(project.id);}}>
      <span className="project-folder-icon" aria-hidden="true"><Icon name="folder"/></span>
      <span>{project.name}{!project.enabled && <small>{t("已暂停", "Paused")}</small>}</span>
      {project.pinned && <span className="active-dot" title={t("已置顶", "Pinned")}/>}
    </button></RowActions>;
  };

  if (auth !== 'ready') return <main className="lock-screen"><h1><Wordmark/></h1><p>{auth === 'loading' ? t("正在连接本机记忆服务…", "Connecting to the local service…") : t("从本机打开你的记忆工作区", "Open your workspace locally")}</p>{auth === 'locked' && <><p className="muted">{t("在启动服务后，另开终端执行下方命令。登录链接仅生效一次。", "Start the service and run this command in another terminal. The login link works once.")}</p><code>{t("memory-hub --data-dir <数据目录> open", "memory-hub --data-dir <data directory> open")}</code><small role="alert">{error}</small></>}</main>;

  if (!hub) return <div className="shell">
    <aside className="sidebar">
      <div className="brand"><Wordmark/></div>
      <div className="project-heading">{t("我的项目", "My projects")}</div>
      <nav aria-label={t("项目", "Projects")}>
      {index.filter(project => !project.archived).map(project =>
        <button key={project.id} aria-current={projectId === project.id || undefined}
          className={'project-item' + (projectId === project.id ? ' active' : '')}
          onClick={() => {chooseProject(project.id);}}>
          <span className="project-folder-icon" aria-hidden="true"><Icon name="folder"/></span>
          <span>{project.name}</span>
        </button>)}
      </nav>
    </aside>
    <main className="workspace"><p role="status">{t("正在加载项目统计和设置…", "Loading project stats and settings…")}</p></main>
  </div>;

  const pausedSources = hub.discovery.filter(source => !source.enabled).length;
  const activeReadingControls = section === 'conversations' && !!selected && !!session;
  const showBackToChats = !!selected && ['tools', 'settings', 'tasks'].includes(section);
  return <div className={'shell' + (sidebarOpen ? '' : ' sidebar-collapsed')}>
    <aside className="sidebar" inert={create}><a className="brand" href="/ui/"><span><Wordmark/></span></a>
      <div className="project-heading"><button className="text-button project-toggle" aria-expanded={projectsOpen} onClick={() => {showProjects(!projectsOpen);searchProjects('');}}>
        <span>{projectsOpen ? t('收起项目','Collapse') : t('全部项目','All projects')}</span><Icon name="chevronsUpDown"/></button><button className="icon-button" aria-label={t("创建项目", "Create project")} title={t("创建项目", "Create project")} onClick={openCreate}><Icon name="plus"/></button></div>
      <nav aria-label={t("项目", "Projects")}>
        {projectsOpen && <input type="search" placeholder={t('搜索项目','Find project')} value={projectQuery}
          onChange={e => searchProjects(e.target.value)}/>}
        {projectsOpen || !selected ? activeProjects.filter(p => p.name.toLowerCase().includes(projectQuery.toLowerCase())).map(projectButton) : projectButton(selected)}
        {archivedProjects.length > 0 && <button className="new-project global-settings"
          aria-expanded={showArchivedProjects} onClick={() => setShowArchivedProjects(value => !value)}>
          <Icon name="folder"/>{t("已归档项目", "Archived projects")} <small className="count-muted">{archivedProjects.length}</small>
        </button>}
        {showArchivedProjects && archivedProjects.filter(p => projectsOpen || p.id !== projectId).map(projectButton)}
      </nav>
      {!hub?.projects.length && <p className="sidebar-empty">{t("创建项目后，在这里切换和查找对话。", "Create a project to browse and search conversations.")}</p>}
      {selected && <>
        <div className="project-links">
          <button className={'shortcut-btn' + (section === 'tools' ? ' selected' : '')} onClick={()=>setSection('tools')}><Icon name="plug"/><span>{t('工具接入','Tools')}</span></button>
          <button className={'shortcut-btn' + (section === 'settings' ? ' selected' : '')} onClick={()=>setSection('settings')}><Icon name="sliders"/><span>{t('项目设置','Project settings')}</span></button>
        </div>
        <button className="add-agent-side" type="button" onClick={openAddAgent}><Icon name="plus"/>{t('添加 Agent', 'Add agent')}</button>
      </>}
      <div className="chat-host" ref={setChatHost}/>
      <div className="sidebar-secondary">
        <button className={'new-project global-settings' + (section === 'tasks' ? ' selected' : '')} onClick={()=>setSection('tasks')}>
          <Icon name="activity"/><span>{t('任务中心','Task center')}</span>{scanning > 0 && <strong className="count-pill">{scanning}</strong>}
        </button>
        <button className="new-project global-settings" aria-haspopup="dialog" onClick={() => {setPreview(null); setPreferences(true);}}>
          <Icon name="settings"/><span>{t("设置", "Settings")}</span>
        </button>
      </div>
    </aside>
    <div className="workspace" inert={create}>
      <header className="topbar">
        <div className="topbar-left">
          <button type="button" className="icon-button sidebar-collapse-btn" aria-pressed={!sidebarOpen}
            aria-label={t("切换侧栏", "Toggle sidebar")} title={t("切换侧栏", "Toggle sidebar")}
            onClick={() => setSidebarOpen(value => !value)}><Icon name="panelLeft"/></button>
          <h1 title={selected?.primary_path || undefined}>{selected?.name || t("项目工作区", "Workspace")}</h1>
          {selected && <span className="topbar-sep" aria-hidden="true"><Icon name="chevronRight"/></span>}
          {selected && <nav className="tabs" aria-label={t("工作区页面", "Workspace pages")}>
            {[['conversations', 'chat', t("项目对话", "Chats")], ['handoffs', 'handoff', t("交接", "Handoffs")], ['collaboration', 'columns', t("协作看板", "Board")]].map(([id, icon, text]) =>
              <button key={id} aria-current={section === id ? 'page' : undefined} className={section === id ? 'selected' : ''}
                onClick={() => {if (id === 'conversations' && topic) openTopic(''); else setSection(id); setPreview(null);}}>
                <Icon name={icon}/>{text}
              </button>)}
          </nav>}
        </div>
        <div className="topbar-right">
          {activeReadingControls && <div className="reader-topbar-controls">
            <button type="button" className="icon-button" disabled={fontSize <= 14}
              aria-label={t("减小字号", "Decrease font size")} title={t("减小字号", "Decrease font size")}
              onClick={() => changeFontSize(fontSize - 1)}><Icon name="minus"/></button>
            <span className="font-size-readout" aria-live="polite">{fontSize}</span>
            <button type="button" className="icon-button" disabled={fontSize >= 22}
              aria-label={t("增大字号", "Increase font size")} title={t("增大字号", "Increase font size")}
              onClick={() => changeFontSize(fontSize + 1)}><Icon name="plus"/></button>
            <span className="topbar-divider" aria-hidden="true"/>
            <button type="button" className={'icon-button' + (outlineOpen ? ' is-active' : '')}
              aria-pressed={outlineOpen} aria-label={t("切换对话目录", "Toggle outline")} title={t("切换对话目录", "Toggle outline")}
              onClick={() => toggleOutline()}><Icon name="panelRight"/></button>
          </div>}
          {showBackToChats && <button type="button" className="button subtle topbar-back"
            onClick={() => setSection('conversations')}><Icon name="chat"/><span>{t("返回对话", "Back to chats")}</span></button>}
          <button disabled={pending.has("scan")} className="icon-button" title={t("补扫本机记录", "Rescan local history")} aria-label={t("补扫本机记录", "Rescan local history")}
            onClick={() => void operate('scan', async () => {await act({action: 'scan'});}, t("已完成一次补扫", "Scan complete"))}><Icon name="sync"/></button>
        </div>
      </header>
      <div className="workspace-body">
      {error && <div className="banner error" role="alert"><strong>{t("操作未完成", "Action failed")}</strong><span>{error}</span><button onClick={() => setError('')}>{t("关闭", "Close")}</button></div>}
      {linkedTopic?.projectId === projectId && <div className="banner success" role="status">
        <span>{t("已关联到「", "Linked to “")}{linkedTopic.topic.name}」 · {linkedTopic.topic.session_count} {t("个会话", " chats")}</span>
        <button className="linked-topic-link" onClick={() => {openTopic(linkedTopic.topic.id); setLinkedTopic(null);}}>{t("查看主题 →", "View topic →")}</button>
        <button onClick={() => setLinkedTopic(null)}>{t("关闭", "Close")}</button>
      </div>}
      {notice && <div className="banner success" role="status">{notice}<button onClick={() => setNotice('')}>{t("关闭", "Close")}</button></div>}
      {section === 'tasks' ? <section className="settings-page v4-page">
        <div className="section-title">
          <h2>{t('任务中心','Task center')}</h2>
          <p>{t(`所有项目 · ${scanning} 个待处理，${pausedSources} 个已暂停 · 暂停来源会停止后续采集，重启后保留进度和暂停状态。`,
            `All projects · ${scanning} pending, ${pausedSources} paused · Pausing stops future collection. Progress and pause state survive restarts.`)}</p>
        </div>
        <div className="section-bar">
          <span>{t('采集任务', 'Collection tasks')}</span>
          {selected && <button type="button" className="text-button" onClick={() => setSection('tools')}>
            {t('管理来源', 'Manage sources')}<Icon name="chevronRight"/></button>}
        </div>
        {!hub.discovery.length && <p className="muted">{t('暂无采集来源','No sources yet')}</p>}
        <div className="v4-list">
        {hub.discovery.map(item => {
          const total = Math.max(0, Object.values(item.counts).reduce((sum, count) => sum + count, 0) - (item.counts.baseline || 0));
          const done = Math.max(0, total - (item.counts.pending || 0));
          const ownerName = hub.projects.find(p => p.id === item.project_id)?.name;
          return <div className="source-row v4-job" key={item.id}>
            <AgentIcon tool={item.tool} label={item.name || sessionToolLabels[item.tool] || item.tool} size={26}/>
            <div>
              <div className="v4-job-head">
                <strong>{item.name || sessionToolLabels[item.tool] || item.tool}</strong>
                {ownerName && <button type="button" className="jump-link" onClick={()=>{chooseProject(item.project_id);setSection('tools');}}>
                  {ownerName}<Icon name="chevronRight"/></button>}
              </div>
              <div className="v4-job-status">
                <span className={!item.enabled ? '' : item.counts.pending ? 'tone-active' : 'tone-done'}>
                  {!item.enabled ? t('已暂停','Paused') : item.counts.pending ? t('待处理','Pending') : t('监听中','Watching')}
                </span>
                {item.enabled && total > 0 && item.counts.pending > 0 && <progress max={total} value={done}/>}
                <small>{scanProgress(item.counts)}</small>
              </div>
              <code>{item.root}</code>
            </div>
            <button className="button" disabled={pending.has(item.id)} onClick={()=>void operate(item.id,async()=>{
              await api('discovery',{operation:'toggle',id:item.id,enabled:!item.enabled,background:true});
            })}>{item.enabled ? <><Icon name="pause"/>{t('暂停','Pause')}</> : <><Icon name="play"/>{t('继续','Resume')}</>}</button>
          </div>;
        })}
        </div>
      </section> : !selected && archivedProjects.length ? <section className="welcome">
        <h2>{t("当前没有未归档的项目", "No active projects")}</h2>
        <button className="button" onClick={() => setShowArchivedProjects(true)}>{t("查看已归档项目", "View archived projects")}</button>
        <button className="button primary" onClick={openCreate}>{t("新建项目", "New project")}</button>
      </section> : !selected ? <section className="welcome"><BrandMark/><h2>{t("从一个项目开始", "Start with a project")}</h2><p>{t("添加本地项目目录，接入 Codex 或 Cursor。", "Add a local folder and connect Codex or Cursor.")}<br/>{t("之后可以在这里搜索对话、阅读原文和查看来源。", "Search chats and read their original sources here.")}</p><button className="button primary" onClick={openCreate}>{t("创建第一个项目", "Create your first project")}<Icon name="arrow"/></button><div className="welcome-tools"><span>Codex</span><span>Cursor</span><span>{t("共享原文 · 本机保存", "Shared transcripts · Stored locally")}</span></div></section> : section === 'collaboration' ?
        selected.enabled && !selected.archived ?
          <CollaborationBoard key={projectId} projects={[selected]} projectId={projectId}
            capabilities={hub.collaboration} openSource={openSource} openSettings={() => setSection('settings')}/> :
          <section className="welcome"><h2>{selected.archived ? t("项目已归档", "Project archived") : t("项目已暂停", "Project paused")}</h2>
            <button className="button" disabled={busy} onClick={() => selected.archived ? changeProjectArchive(selected) : changeProjectPause(selected)}>{t("恢复项目", "Resume project")}</button>
          </section> :
        section === 'handoffs' ? <ProjectHandoffs key={projectId} project={selected}
          resume={() => changeProjectPause(selected)} busy={busy} agentWritesEnabled={!!hub?.allow_agent_handoff_writes}/> :
        section === 'conversations' ? <ConversationPane chatHost={chatHost} key={projectId} discovery={hub.discovery} selected={selected} projectId={projectId}
          query={query} setQuery={value => {setSession(null); setQuery(value);}}
          tool={tool} setTool={value => {setSession(null); setTool(value);}}
          device={device} setDevice={value => {setSession(null); setDevice(value);}}
          topic={topic} setTopic={value => {setSession(null); setTopic(value);}} topics={topics}
          conversations={conversations} nextOffset={nextOffset} snapshot={snapshot}
          archiveFilter={archiveFilter} setArchiveFilter={value => {setSession(null); setArchiveFilter(value);}}
          archiveVersion={archiveVersion} pinVersion={pinVersion} archiveChanged={refreshConversationList}
          includeSubagents={includeSubagents} setIncludeSubagents={value => {setSession(null); setIncludeSubagents(value);}}
          session={session} setSession={setSession} messages={messages} cursor={cursor} busy={busy}
          loadingMessages={loadingMessages} loadingMore={loadingMore}
          listReady={list.accepted === list.token()} deviceName={deviceName} date={date} setSection={setSection}
          moreSessions={moreSessions} moreMessages={moreMessages} run={run} act={act} linkTopic={linkTopic} setError={setError}
          resume={() => changeProjectPause(selected)} agentLabels={agentLabels}
          fontSize={fontSize} outlineOpen={outlineOpen} onToggleOutline={toggleOutline} onChangeFontSize={changeFontSize}/>
          : section === 'tools' ? <ToolsPage key={projectId} hub={hub!} selected={selected} projectId={projectId}
            pending={pending} operate={operate} cursorRoot={cursorRoot} setCursorRoot={setCursorRoot} cursorChoices={cursorChoices}
            date={date} run={run} apiPost={(path, body) => api(path, body)}
            refreshSources={refresh} autoOnboarding={autoOnboarding[projectId]}
            retryAutoOnboarding={tool => void detectAgents(projectId, tool)}
            openTasks={() => setSection('tasks')}
            installationRow={installationRow} renderPreview={renderPreview}/>
          : <ProjectSettings key={projectId} openTopic={openTopic} selected={selected} projectId={projectId} busy={busy} topics={topics} extraPaths={extraPaths} setExtraPaths={setExtraPaths} run={run} act={act} download={download}/>}
      {section !== 'conversations' && <footer className="workspace-footer"><span>Memory Hub</span><span>{t("历史记录仅供参考，请以当前要求和验证结果为准。", "History is for reference. Follow the latest request and verified results.")}</span></footer>}
      </div>
    </div>
    {preferences && <Preferences language={language} changeLanguage={changeLanguage} version={appVersion}
      fontSize={fontSize} onChangeFontSize={changeFontSize}
      outlineOpen={outlineOpen} onToggleOutline={toggleOutline}
      close={() => {setPreferences(false); setPreview(null);}}
      feedback={error || notice}
      appearance={<label className="appearance-setting">
          <span>{t("外观", "Appearance")}</span>
          <select value={theme} disabled={savingTheme}
            onChange={event => void changeTheme(appearance(event.target.value))}>
            <option value="light">{t("亮色", "Light")}</option>
            <option value="dark">{t("暗色", "Dark")}</option>
            <option value="system">{t("跟随系统", "System")}</option>
          </select>
</label>}
      integration={<GlobalSettings hub={hub} busy={busy} previewPanel={previewPanel} installationRow={installationRow} run={run} act={act} loadPreview={toolName => void run(async () => {setPreview(await api<Preview>('integration', {operation: 'preview_global', tool: toolName}));})} loadGlobalHookPreview={toolName => void run(async () => {setPreview(await api<Preview>('integration', {operation: 'preview_global_hooks', tool: toolName}));})}/>}
      sync={<SyncSettings api={api} changed={refresh}/>}/>}
    {renameProject && <RenameDialog label={t("项目名称", "Project name")} initial={renameProject.name} close={() => setRenameProject(null)}
      save={async name => {
        await act({action: 'project_rename', project_id: renameProject.id, name});
        await refresh();
        setNotice(t("项目已重命名", "Project renamed"));
      }}/>}
    {create && <CreateProjectDialog hub={hub} busy={busy} dialog={createDialog}
      projectPath={projectPath} projectName={projectName} setProjectName={setProjectName}
      selectProjectPath={selectProjectPath} close={() => setCreate(false)}
      submit={name => run(async () => {
        const result = await act({action: 'project_open', name, path: projectPath});
        setCreate(false);
        await refresh();
        const id = String(result.id);
        chooseProject(id);
        setSection(result.created ? 'tools' : 'conversations');
        setNotice(result.created ? t("项目已创建，接下来接入工具", "Project created. Connect your tools next.") : t("已打开已有项目", "Existing project opened"));
        if (result.created) void detectAgents(id);
      })}
      />}
  </div>;
}
