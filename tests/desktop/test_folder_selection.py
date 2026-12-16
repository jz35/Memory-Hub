import json
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from memory_hub.config import HubConfig
from memory_hub.api.app import create_app
from ..api.test_web import BASE, login


def test_project_open_reuses_exact_directory_and_preserves_child_projects(tmp_path):
    config = HubConfig.initialize(tmp_path / 'data')
    root = tmp_path / '项目 with spaces'
    child = root / 'child'
    child.mkdir(parents=True)
    with TestClient(create_app(config), base_url=BASE) as ui:
        headers, _ = login(ui, config)
        def open_folder(path, name=''):
            return ui.post('/api/ui/action', headers=headers,
                           json={'action': 'project_open', 'path': str(path), 'name': name})
        first = open_folder(root)
        assert first.status_code == 200, first.text
        assert first.json()['created'] is True
        again = open_folder(root / '.')
        assert again.json() == {'id': first.json()['id'], 'created': False}
        nested = open_folder(child, 'Child')
        assert nested.status_code == 200
        assert nested.json()['id'] != first.json()['id']
        projects = ui.get('/api/ui/state').json()['projects']
        assert len(projects) == 2
        assert next(p for p in projects if p['id'] == first.json()['id'])['name'] == root.name
        assert open_folder(tmp_path / 'missing').status_code == 400
        file = root / 'file.txt'
        file.write_text('synthetic', encoding='utf-8')
        assert open_folder(file).status_code == 400
        assert ui.post('/api/ui/action', headers=headers, json={
            'action': 'pause', 'project_id': first.json()['id']}).status_code == 200
        assert open_folder(root).json()['id'] == first.json()['id']
        assert len(ui.get('/api/ui/state').json()['projects']) == 2


def test_native_folder_dialog_is_narrow_and_checks_page_origin(tmp_path):
    from memory_hub.desktop.folders import FolderBridge
    folder = tmp_path / '中文 project'
    folder.mkdir()
    url = ['http://127.0.0.1:8765/ui/']
    calls = []
    def dialog(kind, **options):
        calls.append((kind, options))
        return (str(folder),)
    window = SimpleNamespace(get_current_url=lambda: url[0], create_file_dialog=dialog)
    bridge = FolderBridge(SimpleNamespace(window=window, service=SimpleNamespace(config=SimpleNamespace(port=8765)),
                                         webview=SimpleNamespace(FileDialog=SimpleNamespace(FOLDER=20))))
    assert [name for name in dir(bridge) if not name.startswith('_')] == ['choose_directories']
    assert bridge.choose_directories() == [str(folder.resolve())]
    window.create_file_dialog = lambda *a, **k: None
    assert bridge.choose_directories() == []
    for invalid in ('https://example.com/ui/', 'http://127.0.0.1:9999/ui/', 'http://127.0.0.1:8765/other'):
        url[0] = invalid
        with pytest.raises(ValueError, match='Memory Hub'):
            bridge.choose_directories()
    assert len(calls) == 1


def test_native_drop_preserves_full_paths_and_rejects_files(tmp_path):
    from memory_hub.desktop.folders import FolderBridge
    folder = tmp_path / "中文 'folder'"
    folder.mkdir()
    file = tmp_path / 'file.txt'
    file.write_text('synthetic', encoding='utf-8')
    scripts = []
    def blocked_eval(_):
        raise RuntimeError('Content Security Policy forbids eval')
    window = SimpleNamespace(get_current_url=lambda: 'http://127.0.0.1:8765/ui/',
                             evaluate_js=blocked_eval, run_js=scripts.append)
    bridge = FolderBridge(SimpleNamespace(window=window, service=SimpleNamespace(config=SimpleNamespace(port=8765))))
    bridge._drop({'clientX': 100, 'clientY': 200, 'dataTransfer': {'files': [
        {'name': folder.name, 'pywebviewFullPath': str(folder)},
    ]}})
    assert len(scripts) == 1 and 'memoryhub:folders' in scripts[0]
    assert '\\u4e2d' in scripts[0] or '中文' in scripts[0]
    scripts.clear()
    bridge._drop({'clientX': 1, 'clientY': 2, 'dataTransfer': {'files': [
        {'name': file.name, 'pywebviewFullPath': str(file)},
    ]}})
    assert len(scripts) == 1 and 'error' in scripts[0]


def test_native_picker_replies_to_state_requests_without_eval(tmp_path):
    from memory_hub.desktop.folders import FolderBridge

    url = ['http://127.0.0.1:8765/ui/']
    scripts, dialogs = [], []

    def choose(kind, **options):
        dialogs.append(options['allow_multiple'])
        return (str(tmp_path),) if options['allow_multiple'] else None

    window = SimpleNamespace(get_current_url=lambda: url[0], create_file_dialog=choose, run_js=scripts.append)
    bridge = FolderBridge(SimpleNamespace(window=window, service=SimpleNamespace(config=SimpleNamespace(port=8765)),
                                         webview=SimpleNamespace(FileDialog=SimpleNamespace(FOLDER=20))))
    request_id = 'eedd7620-0780-441e-8290-69f2c3ea3e19'
    request = {'id': request_id, 'multiple': True}
    bridge._on_state('change', 'unrelated', request)
    bridge._on_state('delete', 'memoryHubFolderRequest', request)
    bridge._on_state('change', 'memoryHubFolderRequest', {**request, 'id': 'invalid'})
    assert dialogs == scripts == []

    bridge._on_state('change', 'memoryHubFolderRequest', request)
    bridge._on_state('change', 'memoryHubFolderRequest', {**request, 'multiple': False})
    assert dialogs == [True, False]
    assert all('memoryhub:folder-result' in script for script in scripts)
    payloads = [json.JSONDecoder().raw_decode(script.partition('{detail: ')[2])[0] for script in scripts]
    assert payloads == [
        {'id': request_id, 'paths': [str(tmp_path.resolve())]},
        {'id': request_id, 'paths': []},
    ]
    url[0] = 'https://example.com/ui/'
    with pytest.raises(ValueError, match='Memory Hub'):
        bridge._on_state('change', 'memoryHubFolderRequest', request)
    assert dialogs == [True, False]
