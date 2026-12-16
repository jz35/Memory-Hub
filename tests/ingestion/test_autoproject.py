import json
import os

import pytest

from memory_hub.ingestion.autoproject import ProjectScout, project_root, resolve_cursor_folder
from memory_hub.ingestion.collector import Collector
from memory_hub.config import HubConfig
from memory_hub.ingestion.discovery import DiscoveryManager
from memory_hub.retrieval.labels import cursor_slug
from memory_hub.storage.store import HubStore


def codex(path, cwd, text='新会话内容'):
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {'type': 'session_meta', 'payload': {'id': path.stem, 'cwd': str(cwd)}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': text}},
    ]
    path.write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in records), encoding='utf-8')


def cursor_chat(projects, directory, text):
    folder = projects / cursor_slug(str(directory)) / 'agent-transcripts' / 'chat'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'chat.jsonl').write_text(json.dumps(
        {'role': 'user', 'message': {'content': [{'type': 'text', 'text': text}]}},
        ensure_ascii=False) + '\n', encoding='utf-8')
    return folder.parent


def hub(tmp_path, history=True):
    config = HubConfig.initialize(tmp_path / 'hub')
    workspace = tmp_path / 'Projects'
    workspace.mkdir()
    config.auto_roots = [str(workspace)]
    config.auto_history = history
    config.codex_sessions = str(tmp_path / 'sessions')
    config.cursor_projects = str(tmp_path / 'cursor-projects')
    (tmp_path / 'sessions').mkdir()
    (tmp_path / 'cursor-projects').mkdir()
    store = HubStore(config.db_path)
    discovery = DiscoveryManager(store)
    collector = Collector(store, [], discovery=discovery, scout=ProjectScout(store, discovery, config))
    return config, store, collector, workspace


def texts(store, pid):
    return sorted(m['text'] for m in store.export(pid)['messages'])


def project_named(store, name):
    return next(p['id'] for p in store.list_projects() if p['name'] == name)


@pytest.mark.skipif(os.name != 'nt', reason='Cursor folder names encode a Windows drive letter')
def test_cursor_folder_name_resolves_hyphenated_and_dotted_directories(tmp_path):
    target = tmp_path / 'my-app' / 'v1.2 beta'
    target.mkdir(parents=True)
    (tmp_path / 'my').mkdir()
    assert resolve_cursor_folder(cursor_slug(str(target)).replace('.', '-').replace(' ', '-')) == target
    assert resolve_cursor_folder(cursor_slug(str(tmp_path / 'missing'))) is None
    assert resolve_cursor_folder('empty-window') is None
    assert resolve_cursor_folder('1792569687541') is None


@pytest.mark.skipif(os.name != 'nt', reason='Cursor folder names encode a Windows drive letter')
def test_ambiguous_cursor_folder_name_is_not_guessed(tmp_path):
    (tmp_path / 'a-b').mkdir()
    (tmp_path / 'a' / 'b').mkdir(parents=True)
    assert resolve_cursor_folder(cursor_slug(str(tmp_path / 'a-b'))) is None


def test_project_root_uses_first_level_or_shallowest_git_repository(tmp_path):
    root = tmp_path / 'Projects'
    (root / 'app' / 'src').mkdir(parents=True)
    (root / 'course' / 'hw1' / '.git').mkdir(parents=True)
    (root / 'course' / 'hw1' / 'part').mkdir()
    assert project_root(root / 'app' / 'src', [root]) == root / 'app'
    assert project_root(root / 'course' / 'hw1' / 'part', [root]) == root / 'course' / 'hw1'
    assert project_root(root, [root]) is None
    assert project_root(tmp_path / 'elsewhere', [root]) is None


def test_new_codex_working_directory_creates_project_and_backfills(tmp_path):
    config, store, collector, workspace = hub(tmp_path)
    (workspace / 'app' / 'src').mkdir(parents=True)
    codex(tmp_path / 'sessions' / '2026' / 'old.jsonl', workspace / 'app' / 'src', '旧需求')
    collector.scan_once()
    collector.scan_once()
    pid = project_named(store, 'app')
    assert texts(store, pid) == ['旧需求']
    codex(tmp_path / 'sessions' / '2026' / 'new.jsonl', workspace / 'app', '新需求')
    collector.scan_once()
    assert texts(store, pid) == ['新需求', '旧需求']
    assert len(store.list_projects()) == 1
    store.close()


def test_history_setting_off_only_collects_later_sessions(tmp_path):
    config, store, collector, workspace = hub(tmp_path, history=False)
    (workspace / 'app').mkdir()
    codex(tmp_path / 'sessions' / 'old.jsonl', workspace / 'app', '旧需求')
    collector.scan_once()
    pid = project_named(store, 'app')
    codex(tmp_path / 'sessions' / 'new.jsonl', workspace / 'app', '新需求')
    collector.scan_once()
    assert texts(store, pid) == ['新需求']
    store.close()


def test_sessions_outside_roots_never_create_projects_or_store_bodies(tmp_path):
    config, store, collector, workspace = hub(tmp_path)
    (tmp_path / 'private').mkdir()
    codex(tmp_path / 'sessions' / 'private.jsonl', tmp_path / 'private', 'SECRET')
    codex(tmp_path / 'sessions' / 'root.jsonl', workspace, 'ROOT_ITSELF')
    collector.scan_once()
    assert store.list_projects() == []
    assert store.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
    assert store.status()['unassigned'] == 0
    store.close()


@pytest.mark.skipif(os.name != 'nt', reason='Cursor folder names encode a Windows drive letter')
def test_cursor_workspace_creates_project_and_both_tools_share_it(tmp_path):
    config, store, collector, workspace = hub(tmp_path)
    app = workspace / 'app'
    (app / 'docs').mkdir(parents=True)
    cursor_chat(tmp_path / 'cursor-projects', app, 'Cursor 的讨论')
    cursor_chat(tmp_path / 'cursor-projects', app / 'docs', '子目录里的讨论')
    codex(tmp_path / 'sessions' / 'a.jsonl', app, 'Codex 的讨论')
    collector.scan_once()
    collector.scan_once()
    pid = project_named(store, 'app')
    assert texts(store, pid) == ['Codex 的讨论', 'Cursor 的讨论', '子目录里的讨论']
    assert len(store.list_projects()) == 1
    store.close()


@pytest.mark.skipif(os.name != 'nt', reason='Cursor folder names encode a Windows drive letter')
def test_existing_project_gets_missing_cursor_source_without_claiming_sibling(tmp_path):
    config, store, collector, workspace = hub(tmp_path)
    outside = tmp_path / 'course' / 'EEC'
    outside.mkdir(parents=True)
    sibling = tmp_path / 'course' / 'EEC-v2'
    sibling.mkdir()
    pid = store.create_project('EEC', [str(outside)])
    cursor_chat(tmp_path / 'cursor-projects', outside, '已有项目的 Cursor 讨论')
    cursor_chat(tmp_path / 'cursor-projects', sibling, 'SIBLING')
    collector.scan_once()
    collector.scan_once()
    assert texts(store, pid) == ['已有项目的 Cursor 讨论']
    assert len(store.list_projects()) == 1
    store.close()


def test_paused_auto_project_is_not_recreated_or_collected(tmp_path):
    config, store, collector, workspace = hub(tmp_path)
    (workspace / 'app').mkdir()
    codex(tmp_path / 'sessions' / 'a.jsonl', workspace / 'app', '第一段')
    collector.scan_once()
    pid = project_named(store, 'app')
    assert collector.scout.auto_projects()[0]['project_id'] == pid
    store.pause(pid)
    codex(tmp_path / 'sessions' / 'b.jsonl', workspace / 'app', '暂停后')
    collector.scan_once()
    assert len(store.list_projects()) == 1
    assert store.db.execute("SELECT count(*) FROM messages WHERE text='暂停后'").fetchone()[0] == 0
    store.close()


def test_roots_added_later_pick_up_previously_seen_sessions(tmp_path):
    config, store, collector, workspace = hub(tmp_path)
    later = tmp_path / 'Later'
    (later / 'tool').mkdir(parents=True)
    codex(tmp_path / 'sessions' / 'a.jsonl', later / 'tool', '先前的会话')
    collector.scan_once()
    assert store.list_projects() == []
    config.auto_roots.append(str(later))
    collector.scan_once()
    collector.scan_once()
    assert texts(store, project_named(store, 'tool')) == ['先前的会话']
    store.close()
