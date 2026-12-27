import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from starlette.testclient import TestClient

from memory_hub.api.auth import LocalAuth
from memory_hub.config import HubConfig
from memory_hub.common import canonical
from memory_hub.ingestion.collector import Collector
from memory_hub.api.app import create_app
from memory_hub.runtime import Runtime, RuntimeSlot
from memory_hub.storage.store import HubStore

BASE = 'http://127.0.0.1:8765'


def login(client, config):
    ticket = client.post('/admin/action', json={'action': 'ui_ticket'}, headers={
        'Authorization': 'Bearer ' + config.admin_token}).json()
    assert 'ticket' in ticket, ticket
    result = client.post('/api/ui/session', json={'ticket': ticket['ticket']},
                         headers={'Origin': BASE})
    assert result.status_code == 200, result.text
    return {'Origin': BASE, 'X-CSRF-Token': result.json()['csrf']}, ticket['ticket']


def test_claude_manual_registration_and_filtered_search(tmp_path, monkeypatch):
    root = tmp_path / 'claude-config' / 'projects'
    root.mkdir(parents=True)
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(root.parent))
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as store:
        project = store.create_project('Claude project', [str(tmp_path / 'repo')])
    row = {'type': 'user', 'uuid': 'message', 'sessionId': 'session', 'cwd': str(tmp_path / 'repo'),
           'message': {'role': 'user', 'content': 'needle example'}}
    (root / 'session.jsonl').write_text(json.dumps(row) + '\n', encoding='utf-8')

    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        assert client.get('/api/ui/state').json()['defaults']['claude_root'] == str(root)
        response = client.post('/api/ui/discovery', headers=headers, json={
            'tool': 'claude', 'root': str(root), 'project_id': project, 'include_history': True,
        })
        assert response.status_code == 200, response.json()
        found = client.get('/api/ui/conversations', params={'project_id': project, 'tool': 'claude', 'query': 'needle'})
        assert found.status_code == 200, found.json()
        assert [item['id'] for item in found.json()['items']] == ['claude:session']


def test_browser_state_reports_diagnostic_ownership_for_shared_codex_root(tmp_path):
    from memory_hub.ingestion.discovery import DiscoveryManager

    config = HubConfig.initialize(tmp_path / 'hub')
    root, alpha, beta = (tmp_path / name for name in ('sessions', 'alpha', 'beta'))
    root.mkdir()
    path = root / 'alpha.jsonl'
    records = [
        {'type': 'session_meta', 'payload': {'cwd': str(alpha), 'id': 'alpha'}},
        {'type': 'response_item', 'payload': {'type': 'function_call_output', 'output': 'x' * 20000}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': 'after output'}},
    ]
    path.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
    with closing(HubStore(config.db_path)) as store:
        first = store.create_project('Alpha', [str(alpha)])
        second = store.create_project('Beta', [str(beta)])
        discovery = DiscoveryManager(store)
        for project in (first, second):
            discovery.register(project, 'codex', str(root), include_history=True)
        Collector(store, [], record_limit=4096, discovery=discovery).scan_once()
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        issue, = [row for row in client.get('/api/ui/diagnostics').json()['sources'] if row['status'] == 'warning']
        assert issue['tool'] == 'codex' and issue['path'] == str(path)
        assert issue['project_ids'] == [first]
        assert issue['skipped_count'] == 1 and issue['updated_at']


def test_archive_project_and_session_are_independent_and_keep_collecting(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    project_dir = tmp_path / 'repo'
    project_dir.mkdir()
    source = tmp_path / 'sessions'
    source.mkdir()
    with closing(HubStore(config.db_path)) as store:
        project = store.create_project('Archive test', [str(project_dir)])
        other = store.create_project('Other project', [])
        store.add_message(project, 'old', 'codex', 'm1', 'user', 'archive needle',
                          source='fixture', position=0)

    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)

        def action(name, **fields):
            return client.post('/api/ui/action', headers=headers, json={'action': name, **fields})

        def conversations(**filters):
            response = client.get('/api/ui/conversations', params={'project_id': project, **filters})
            assert response.status_code == 200, response.text
            return response.json()

        def search(**filters):
            response = client.get('/api/ui/search', params={'project_id': project, 'query': 'needle', **filters})
            assert response.status_code == 200, response.text
            return response.json()['items']

        def project_state():
            return next(p for p in client.get('/api/ui/state').json()['projects'] if p['id'] == project)

        assert action('discovery_register', project_id=project, tool='codex', root=str(source)).status_code == 200
        initial = conversations()
        assert [row['id'] for row in initial['items']] == ['codex:old']
        assert action('session_archive', project_id=other, session_id='codex:old', archived=True).status_code == 400
        assert action('session_archive', project_id=project, session_id='codex:old', archived=True).status_code == 200
        assert conversations(offset=1, snapshot=initial['snapshot'],
                             archive_version=initial['archive_version'])['archive_changed'] is True
        assert conversations()['items'] == []
        assert conversations(archive_filter='archived')['items'][0]['archived'] is True
        assert conversations(archive_filter='all', query='needle')['items'][0]['id'] == 'codex:old'
        assert search() == []
        assert len(search(include_archived='true')) == 1
        assert action('project_archive', project_id=project, archived=True).status_code == 200
        assert project_state()['archived'] is True
        assert project_state()['enabled'] == 1

        records = [
            {'type': 'session_meta', 'payload': {'id': 'new', 'cwd': str(project_dir)}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': 'new dialogue'}},
        ]
        (source / 'new.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
        assert action('scan').status_code == 200
        assert [row['id'] for row in conversations()['items']] == ['codex:new']
        recent = client.get('/api/ui/overview', params={'project_id': project}).json()['recent_conversations']
        assert [row['id'] for row in recent] == ['codex:new']

        assert action('project_archive', project_id=project, archived=False).status_code == 200
        assert project_state()['archived'] is False
        assert [row['id'] for row in conversations(archive_filter='archived')['items']] == ['codex:old']
        assert action('session_archive', project_id=project, session_id='codex:old', archived=False).status_code == 200
        assert {row['id'] for row in conversations()['items']} == {'codex:old', 'codex:new'}


def test_project_list_uses_local_pin_and_renamed_project_keeps_its_path(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        hub.create_project('A', [])
        project = hub.create_project('Z', [str(tmp_path)])
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        for fields in ({'action': 'project_rename', 'name': '   Renamed   '},
                       {'action': 'project_pin', 'pinned': True}):
            response = client.post('/api/ui/action', headers=headers, json={'project_id': project, **fields})
            assert response.status_code == 200, response.text
        first = client.get('/api/ui/state').json()['projects'][0]
        assert (first['id'], first['name'], first['pinned']) == (project, 'Renamed', True)
        assert first['primary_path'] == canonical(str(tmp_path))


def test_conversation_changes_follow_the_main_conversation(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [])
        other = hub.create_project('B', [])
        for name, date in [('main', '2026-01-01'), ('child', '2026-01-02'), ('recent', '2026-01-03')]:
            hub.add_message(project, name, 'codex', name, 'user', f'{name} needle',
                            source='fixture', position=0, timestamp=date)
        hub.note_session('codex', 'child', kind='subagent', parent_session='main')
        hub.add_message(other, 'child', 'codex', 'elsewhere', 'user', 'foreign needle',
                        source='fixture', position=0, timestamp='2026-01-02')
        hub.archives.set(project, True, session_id='codex:child')  # A pre-existing independent archive.

        with conversation_client(hub, config) as client:
            headers = {'Origin': BASE, 'X-CSRF-Token': client.get('/api/ui/session').json()['csrf']}

            def action(name, session_id='codex:main', **fields):
                return client.post('/api/ui/action', headers=headers, json={
                    'action': name, 'project_id': project, 'session_id': session_id, **fields})

            def page(**filters):
                response = client.get('/api/ui/conversations', params={'project_id': project, **filters})
                assert response.status_code == 200, response.text
                return response.json()

            def ids(result):
                return [item['id'] for item in result['items']]

            children = {'parent_session_id': 'codex:main'}
            assert ids(page(**children)) == ['codex:child']
            before = page()
            assert ids(before) == ['codex:recent', 'codex:main']
            assert action('session_pin', pinned=True).status_code == 200
            assert action('session_pin', 'codex:child', pinned=True).status_code == 400
            assert page(offset=1, snapshot=before['snapshot'], pin_version=before['pin_version'])['pin_changed']
            pinned = page(include_subagents='true')
            assert ids(pinned) == ['codex:main', 'codex:child', 'codex:recent']
            assert pinned['items'][0]['pinned'] is True
            assert action('session_archive', archived=True).status_code == 200
            assert ids(page(include_subagents='true')) == ['codex:recent']
            main, = page(archive_filter='archived')['items']
            assert main['subagent_count'] == 1
            assert ids(page(**children, archive_filter='archived')) == ['codex:child']
            search = client.get('/api/ui/search', params={'project_id': project, 'query': 'child'}).json()
            assert search['items'] == []
            assert action('session_archive', archived=False).status_code == 200
            reader = client.get('/api/ui/messages', params={'project_id': project, 'session_id': 'codex:child'})
            assert reader.json()['archived'] is False
            assert hub.archives.get(project, 'codex:child')['archived'] == 1
            assert action('session_pin', pinned=False).status_code == 200
            assert ids(page()) == ['codex:recent', 'codex:main']


def test_handoff_can_be_renamed_and_removed_without_losing_its_run(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [str(tmp_path)])
        other = hub.create_project('B', [])
        record = hub.create_handoff(project, 'One handoff', 'Detail', [], [], 'cursor')
        run, _ = hub.agent_runs.create(project, record['id'], str(tmp_path), 'fixture')
        with conversation_client(hub, config) as client:
            headers = {'Origin': BASE, 'X-CSRF-Token': client.get('/api/ui/session').json()['csrf']}
            scope = {'project_id': project, 'handoff_id': record['id']}
            url = '/api/ui/handoffs'
            inappropriate = {**scope, 'project_id': other, 'operation': 'remove'}
            assert client.post(url, headers=headers, json=inappropriate).status_code == 400
            rename = {**scope, 'operation': 'rename', 'title': 'New title'}
            assert client.post(url, headers=headers, json=rename).status_code == 200
            assert client.get(url, params=scope).json()['title'] == 'New title'
            remove = {**scope, 'operation': 'remove'}
            assert client.post(url, headers=headers, json=remove).status_code == 200
            assert client.post(url, headers=headers, json=remove).status_code == 200
            assert client.get(url, params={'project_id': project}).json()['items'] == []
            assert client.get(url, params=scope).status_code == 400
            assert hub.agent_runs.get(project, run['id'])['handoff_id'] == record['id']


@pytest.mark.parametrize('path', ['/admin/status', '/api/ui/state', '/api/ui/conversations', '/api/ui/topics'])
def test_startup_reads_wait_for_collector_without_blocking_service(tmp_path, monkeypatch, path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as store:
        project = store.create_project('Fixture', [])
    begin, writing, reading, release = (Event() for _ in range(4))

    def scan(collector):
        if begin.wait(10):
            with collector.store.transaction():
                writing.set()
                release.wait(10)
        return False

    monkeypatch.setattr(Collector, 'scan_once', scan)
    app = create_app(config)

    async def observed(scope, receive, send):
        if scope['type'] == 'http' and scope['path'] == path:
            reading.set()
        await app(scope, receive, send)

    auth = {'Authorization': 'Bearer ' + config.admin_token}
    with TestClient(observed, base_url=BASE) as client, ThreadPoolExecutor(2) as requests:
        try:
            login(client, config)
            begin.set()
            assert writing.wait(5)
            assert client.get('/health').status_code == 200
            first = requests.submit(client.get, path, params={'project_id': project},
                                    headers=auth if path.startswith('/admin/') else None)
            assert reading.wait(5)
            health = requests.submit(client.get, '/health')
            assert health.result(timeout=2).status_code == 200
            ready = requests.submit(client.get, '/admin/ready', headers=auth)
            assert ready.result(timeout=2).json()['config']['data_dir'] == str(config.data_dir)
            assert not first.done()
        finally:
            begin.set()
            release.set()
        assert first.result(timeout=5).status_code == 200
        assert client.get('/admin/ready').status_code == 401


def test_browser_login_ticket_is_one_use_and_cookie_is_not_admin_credential(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with TestClient(create_app(config), base_url=BASE) as client:
        assert client.get('/api/ui/state').status_code == 401
        headers, ticket = login(client, config)
        assert client.get('/api/ui/state').status_code == 200
        assert client.post('/api/ui/session', json={'ticket': ticket},
                           headers={'Origin': BASE}).status_code == 401
        assert client.get('/admin/status').status_code == 401
        assert config.admin_token not in json.dumps(dict(client.cookies))
        assert config.read_token not in client.get('/api/ui/state').text
        assert client.post('/api/ui/action', json={'action': 'scan'}, headers=headers).status_code == 200


def test_auto_project_roots_are_validated_saved_and_used(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    sessions, workspace = tmp_path / 'sessions', tmp_path / 'Projects'
    (workspace / 'app').mkdir(parents=True)
    sessions.mkdir()
    config.codex_sessions, config.cursor_projects = str(sessions), str(tmp_path / 'cursor')
    (sessions / 'a.jsonl').write_text(json.dumps(
        {'type': 'session_meta', 'payload': {'id': 'a', 'cwd': str(workspace / 'app')}}) + '\n', encoding='utf-8')
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        bad = client.post('/api/ui/action', json={'action': 'auto_settings', 'roots': ['relative']},
                          headers=headers)
        assert bad.status_code == 400
        saved = client.post('/api/ui/action', json={'action': 'auto_settings', 'roots': [str(workspace)],
                                                    'include_history': True}, headers=headers)
        assert saved.status_code == 200, saved.text
        state = client.get('/api/ui/state').json()
        assert state['auto']['roots'] == [str(workspace.resolve())]
        assert [p['name'] for p in state['auto']['projects']] == ['app']
    assert HubConfig.load(tmp_path / 'hub').auto_roots == [str(workspace.resolve())]


async def test_rejected_post_is_read_before_the_error_response():
    chunks = [
        {'type': 'http.request', 'body': b'{"action":', 'more_body': True},
        {'type': 'http.request', 'body': b'"scan"}', 'more_body': False},
    ]
    entered = False

    async def app(scope, receive, send):
        nonlocal entered
        entered = True

    async def receive():
        return chunks.pop(0)

    sent = []

    async def send(message):
        if message['type'] == 'http.response.start':
            assert chunks == []
        sent.append(message['type'])

    scope = {'type': 'http', 'method': 'POST', 'path': '/api/ui/action', 'headers': [
        (b'host', b'evil.example'), (b'content-type', b'application/json')]}
    await LocalAuth(app, None)(scope, receive, send)
    assert sent == ['http.response.start', 'http.response.body']
    assert not entered


def test_cookie_writes_require_csrf_and_same_origin(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        assert client.post('/api/ui/action', json={'action': 'scan'}).status_code == 403
        assert client.post('/api/ui/action', json={'action': 'scan'},
                           headers={**headers, 'Origin': 'https://evil.example'}).status_code == 403
        assert client.get('/api/ui/state', headers={'Host': 'evil.example'}).status_code == 403


def test_appearance_defaults_to_light_and_is_restored_after_restart(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    path = config.data_dir / 'config.json'
    settings = json.loads(path.read_text(encoding='utf-8'))
    settings.pop('ui_theme', None)
    path.write_text(json.dumps(settings), encoding='utf-8')
    config = HubConfig.load(config.data_dir)
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        action = {'action': 'appearance_settings', 'ui_theme': 'dark'}
        assert client.get('/api/ui/state').json()['ui_theme'] == 'light'
        assert client.post('/api/ui/action', json=action).status_code == 403
        assert client.post('/api/ui/action', headers=headers, json={**action, 'ui_theme': 'invalid'}).status_code == 400
        assert client.post('/api/ui/action', headers=headers, json={**action, 'ui_theme': 'system'}).status_code == 200
        assert HubConfig.load(config.data_dir).ui_theme == 'system'
        assert 'data-theme="system"' in client.get('/ui/').text
        assert client.post('/api/ui/action', headers=headers, json=action).json() == {'ui_theme': 'dark'}

    restored = HubConfig.load(config.data_dir)
    with TestClient(create_app(restored), base_url=BASE) as client:
        headers, _ = login(client, restored)
        assert client.get('/api/ui/state').json()['ui_theme'] == 'dark'
        assert client.post('/api/ui/action', headers=headers, json={**action, 'ui_theme': 'light'}).status_code == 200
    assert HubConfig.load(config.data_dir).ui_theme == 'light'


def test_project_conversation_search_and_originals_are_scoped(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    store = HubStore(config.db_path)
    pid = store.create_project('A', [str(tmp_path)])
    other = store.create_project('B', [])
    for tool in ('codex', 'cursor'):
        store.add_message(pid, 's', tool, 'm', 'user', '验证码七分钟', source='fixture', position=0)
    store.add_message(other, 'private', 'codex', 'm', 'user', 'PRIVATE', source='fixture', position=0)
    store.close()
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        sessions = client.get('/api/ui/conversations', params={'project_id': pid}).json()
        assert len(sessions['items']) == 2
        found = client.get('/api/ui/conversations', params={
            'project_id': pid, 'tool': 'cursor', 'query': '验证码'}).json()
        assert len(found['items']) == 1 and found['items'][0]['tool'] == 'cursor'
        denied = client.get('/api/ui/messages', params={'project_id': pid, 'session_id': 'codex:private'})
        assert denied.status_code == 400
        messages = client.get('/api/ui/messages', params={'project_id': pid, 'session_id': 'cursor:s'})
        assert messages.json()['items'][0]['text'] == '验证码七分钟'


def test_conversation_title_skips_injected_preamble(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    store = HubStore(config.db_path)
    pid = store.create_project('A', [str(tmp_path)])
    store.add_message(pid, 's', 'codex', '1', 'user', '# AGENTS.md instructions for X\nrules',
                      source='fixture', position=0)
    store.add_message(pid, 's', 'codex', '2', 'user', '真正要做的事', source='fixture', position=1)
    store.close()
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        title = client.get('/api/ui/conversations', params={'project_id': pid}).json()['items'][0]['preview']
        assert title == '真正要做的事'


def test_manual_conversation_title_survives_refresh_and_stays_in_its_project(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [])
        other = hub.create_project('B', [])
        hub.add_message(project, 'chat', 'codex', 'one', 'assistant', '自动标题',
                        source='fixture', position=0)
        with conversation_client(hub, config) as client:
            headers = {'Origin': BASE, 'X-CSRF-Token': client.get('/api/ui/session').json()['csrf']}
            action = {'action': 'session_rename', 'project_id': project,
                      'session_id': 'codex:chat', 'title': ' 手动标题 '}
            assert client.post('/api/ui/action', headers=headers,
                               json={**action, 'project_id': other}).status_code == 400
            response = client.post('/api/ui/action', headers=headers, json=action)
            assert response.status_code == 200, response.text
            hub.add_message(project, 'chat', 'codex', 'two', 'user', '更新后标题',
                            source='fixture', position=1)
            item = client.get('/api/ui/conversations', params={'project_id': project}).json()['items'][0]
            assert (item['preview'], item['title_source']) == ('手动标题', 'manual')
            hub.add_message(other, 'chat', 'codex', 'foreign', 'user', '另一项目',
                            source='fixture', position=2)
            item = client.get('/api/ui/conversations', params={'project_id': other}).json()['items'][0]
            assert (item['preview'], item['title_source'], item['can_rename']) == ('另一项目', 'user', False)
            assert client.post('/api/ui/action', headers=headers, json=action).status_code == 400


def test_browser_can_create_project_enable_discovery_and_preview_onboarding(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    project = tmp_path / 'project'
    project.mkdir()
    root = tmp_path / 'sessions'
    root.mkdir()
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        pid = client.post('/api/ui/action', headers=headers,
                          json={'action': 'project_add', 'name': 'A', 'paths': [str(project)]}).json()['id']
        registered = client.post('/api/ui/discovery', headers=headers, json={
            'operation': 'register', 'project_id': pid, 'tool': 'codex', 'root': str(root)})
        assert registered.status_code == 200
        identity = registered.json()['id']
        for operation in [{'operation': 'backfill'}, {'operation': 'toggle', 'enabled': False}]:
            response = client.post('/api/ui/discovery', headers=headers,
                                   json={**operation, 'id': identity, 'background': True})
            assert response.status_code == 202
        assert not next(r for r in client.get('/api/ui/state').json()['discovery'] if r['id'] == identity)['enabled']
        preview = client.post('/api/ui/integration', headers=headers,
                              json={'operation': 'preview', 'project_id': pid, 'tool': 'codex'})
        assert preview.status_code == 200
        assert config.read_token not in preview.text
        applied = client.post('/api/ui/integration', headers=headers,
                              json={'operation': 'apply', 'id': preview.json()['id']})
        assert applied.status_code == 200
        assert (project / '.codex/config.toml').exists()


def test_new_project_source_preview_requires_browser_session_and_preserves_library(tmp_path, monkeypatch):
    from memory_hub.retrieval.labels import cursor_slug

    config = HubConfig.initialize(tmp_path / 'hub')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    config.codex_sessions = str(tmp_path / 'codex')
    config.cursor_projects = str(tmp_path / 'cursor')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config.codex_root.mkdir()
    cursor = config.cursor_root / cursor_slug(str(workspace)) / 'agent-transcripts'
    cursor.mkdir(parents=True)
    url = '/api/ui/source-preview'
    with TestClient(create_app(config), base_url=BASE) as client:
        assert client.get(url, params={'path': str(workspace)}).status_code == 401
        login(client, config)
        assert client.get(url, params={'path': 'relative'}).status_code == 400
        assert client.get(url, params={'path': str(tmp_path / 'missing')}).status_code == 400
        response = client.get(url, params={'path': str(workspace)})
        assert response.status_code == 200, response.text
        assert {row['tool'] for row in response.json()['sources'] if row['preselected']} == {'codex', 'cursor'}
        state = client.get('/api/ui/state').json()
        assert state['projects'] == [] and state['discovery'] == [] and state['messages'] == 0


@pytest.mark.parametrize('include_history', [False, True])
def test_create_and_enable_discovery_registers_selected_sources_once(tmp_path, include_history, monkeypatch):
    from memory_hub.retrieval.labels import cursor_slug

    config = HubConfig.initialize(tmp_path / 'hub')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    config.codex_sessions = str(tmp_path / 'codex')
    config.cursor_projects = str(tmp_path / 'cursor')
    config.codex_root.mkdir()
    root = config.cursor_root / cursor_slug(str(workspace)) / 'agent-transcripts'
    root.mkdir(parents=True)
    (root / 'history.txt').write_text('user:\nold cursor dialogue\n', encoding='utf-8')
    rows = [
        {'type': 'session_meta', 'payload': {'cwd': str(workspace), 'id': 'old'}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': 'old codex dialogue'}},
    ]
    (config.codex_root / 'old.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    config.claude_root.mkdir(parents=True)

    def write_claude(session_id):
        row = {'type': 'user', 'sessionId': session_id, 'uuid': session_id, 'cwd': str(workspace),
               'message': {'role': 'user', 'content': f'Claude fixture {session_id}'}}
        (config.claude_root / f'{session_id}.jsonl').write_text(json.dumps(row) + '\n', encoding='utf-8')

    write_claude('history')

    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        preview = client.get('/api/ui/source-preview', params={'path': str(workspace)}).json()
        selected = [{key: row[key] for key in ('tool', 'workspace_path', 'source_path')}
                    for row in preview['sources'] if row['preselected']]
        payload = {'path': str(workspace), 'name': 'New project', 'sources': selected}
        if include_history:
            payload['include_history'] = True
        url = '/api/ui/project-discovery'
        assert client.post(url, json=payload).status_code == 403
        response = client.post(url, json=payload, headers=headers)
        assert response.status_code == 200, response.text
        initial = response.json()
        assert initial['created'] is True
        assert {row['tool'] for row in initial['sources'] if row['status'] == 'enabled'} == {'codex', 'cursor', 'claude'}
        repeated = client.post(url, json=payload, headers=headers).json()
        assert repeated['project_id'] == initial['project_id'] and repeated['created'] is False
        assert [row['discovery_id'] for row in repeated['sources']] == [
            row['discovery_id'] for row in initial['sources']
        ]
        assert client.post('/api/ui/action', json={'action': 'scan'}, headers=headers).status_code == 200
        state = client.get('/api/ui/state').json()
        assert len(state['projects']) == 1 and len(state['discovery']) == 3
        assert [row['has_messages'] for row in state['discovery']] == [include_history] * 3
        assert state['messages'] == (3 if include_history else 0)
        write_claude('new')
        assert client.post('/api/ui/action', json={'action': 'scan'}, headers=headers).status_code == 200
        claude = client.get('/api/ui/conversations', params={'project_id': initial['project_id'], 'tool': 'claude'})
        assert {row['id'] for row in claude.json()['items']} == (
            {'claude:history', 'claude:new'} if include_history else {'claude:new'}
        )


@pytest.mark.parametrize('failed_tool', ['cursor', 'claude'])
def test_create_discovery_keeps_success_and_retries_only_failed_source(tmp_path, failed_tool, monkeypatch):
    from memory_hub.retrieval.labels import cursor_slug

    config = HubConfig.initialize(tmp_path / 'hub')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    config.codex_sessions = str(tmp_path / 'codex')
    config.cursor_projects = str(tmp_path / 'cursor')
    config.codex_root.mkdir()
    root = (config.cursor_root / cursor_slug(str(workspace)) / 'agent-transcripts'
            if failed_tool == 'cursor' else config.claude_root)
    root.mkdir(parents=True)
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        preview = client.get('/api/ui/source-preview', params={'path': str(workspace)}).json()
        selected = [{key: row[key] for key in ('tool', 'workspace_path', 'source_path')}
                    for row in preview['sources'] if row['tool'] in ('codex', failed_tool) and row['selectable']]
        root.rmdir()
        url = '/api/ui/project-discovery'
        response = client.post(url, json={'path': str(workspace), 'name': 'New project',
                                         'sources': selected}, headers=headers)
        assert response.status_code == 200, response.text
        result = response.json()
        codex, failed = result['sources']
        assert codex['status'] == 'enabled' and codex['has_messages'] is False
        assert failed['tool'] == failed_tool and failed['status'] == 'failed' and failed['error']
        project_id = result['project_id']
        retry = {'path': str(workspace), 'project_id': project_id, 'sources': [selected[1]]}
        assert client.post(url, json={**retry, 'path': str(other)}, headers=headers).status_code == 400
        root.mkdir()
        repaired = client.post(url, json=retry, headers=headers)
        assert repaired.status_code == 200, repaired.text
        assert repaired.json()['project_id'] == project_id and repaired.json()['created'] is False
        assert [row['tool'] for row in repaired.json()['sources'] if row['status'] == 'enabled'] == [failed_tool]
        state = client.get('/api/ui/state').json()
        assert len(state['projects']) == 1 and len(state['discovery']) == 2
        assert next(row for row in state['discovery'] if row['tool'] == 'codex')['id'] == codex['discovery_id']

        arbitrary = {**selected[0], 'source_path': str(other)}
        refused = client.post(url, json={**retry, 'sources': [arbitrary]}, headers=headers).json()
        assert refused['sources'][0]['status'] == 'failed'
        assert len(client.get('/api/ui/state').json()['discovery']) == 2


def test_conversation_pages_keep_snapshot_when_old_session_receives_new_message(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    store = HubStore(config.db_path)
    pid = store.create_project('A', [str(tmp_path)])
    for i in range(31):
        store.add_message(pid, str(i), 'codex', 'm', 'user', str(i), source='fixture', position=0)
    store.close()
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        first = client.get('/api/ui/conversations', params={'project_id': pid}).json()
        store = HubStore(config.db_path)
        store.add_message(pid, '0', 'codex', 'new', 'assistant', 'new activity', source='fixture', position=1)
        store.close()
        second = client.get('/api/ui/conversations', params={
            'project_id': pid, 'offset': first['next_offset'], 'snapshot': first.get('snapshot', 0)}).json()
        combined = [item['id'] for item in first['items'] + second['items']]
        assert len(set(combined)) == 31


def test_project_paths_keep_first_mapping_primary_and_preview_selected_directory(tmp_path):
    from memory_hub.common import canonical

    config = HubConfig.initialize(tmp_path / 'hub')
    main, extra, outside = (tmp_path / name for name in ('z-main', 'a-extra', 'b-outside'))
    for directory in (main, extra, outside):
        directory.mkdir()
    with closing(HubStore(config.db_path)) as store:
        project = store.create_project('Multi-directory', [str(main)])
        store.create_project('Other', [str(outside)])
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        mapped = client.post('/api/ui/action', headers=headers,
                             json={'action': 'path_add', 'project_id': project, 'path': str(extra)})
        assert mapped.status_code == 200
        app_state = client.get('/api/ui/state').json()
        entry = next(item for item in app_state['projects'] if item['id'] == project)
        assert entry['primary_path'] == canonical(str(main))
        assert set(entry['paths']) == {canonical(str(main)), canonical(str(extra))}

        request = {'operation': 'preview', 'project_id': project, 'tool': 'codex'}
        refused = client.post('/api/ui/integration', headers=headers, json={**request, 'root': str(outside)})
        assert refused.status_code == 400
        preview = client.post('/api/ui/integration', headers=headers, json={**request, 'root': str(extra)})
        assert preview.status_code == 200, preview.text
        assert canonical(preview.json()['root']) == canonical(str(extra))
        applied = client.post('/api/ui/integration', headers=headers,
                              json={'operation': 'apply', 'id': preview.json()['id']})
        assert applied.status_code == 200, applied.text
        assert (extra / '.codex/config.toml').is_file()
        assert not (main / '.codex').exists()


def test_browser_path_mapping_requires_existing_absolute_directory(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    store = HubStore(config.db_path)
    pid = store.create_project('A', [str(tmp_path)])
    store.close()
    with TestClient(create_app(config), base_url=BASE) as client:
        headers, _ = login(client, config)
        response = client.post('/api/ui/action', headers=headers, json={
            'action':'path_add','project_id':pid,'path':'relative-project'})
        assert response.status_code == 400


def test_warm_browser_status_and_conversations_reuse_device_identity(tmp_path, monkeypatch):
    from pathlib import Path

    config = HubConfig.initialize(tmp_path / 'hub')
    store = HubStore(config.db_path)
    project = store.create_project('synthetic', [])
    store.add_message(project, 'chat', 'codex', 'one', 'user', 'synthetic', source='synthetic', position=0)
    store.close()
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        # Warm the service's own store, not the separate seeding connection.
        assert client.get('/api/ui/state').status_code == 200
        reads = []
        original = Path.read_text

        def counted(path, *args, **kwargs):
            if path == config.data_dir / 'device.json':
                reads.append(path)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'read_text', counted)
        for _ in range(3):
            state = client.get('/api/ui/state')
            assert state.status_code == 200
            assert state.json()['projects'][0]['devices']
            page = client.get('/api/ui/conversations', params={'project_id': project})
            assert page.status_code == 200 and len(page.json()['items']) == 1
            sync = client.get('/api/ui/sync')
            assert sync.status_code == 200
            assert sync.json()['device_id'] == page.json()['items'][0]['device_id']
        assert reads == []


def conversation_client(hub, config):
    """Exercise production browser routes without starting a collector."""
    from starlette.applications import Starlette
    from memory_hub.api.admin import bind_action
    from memory_hub.api.app import LocalAuth
    from memory_hub.api.web import BrowserSessions, routes

    sessions = BrowserSessions(config)
    slot = RuntimeSlot(Runtime(config=config, store=hub))
    action = bind_action(slot, sessions, None)
    app = LocalAuth(Starlette(routes=routes(slot, config, sessions, action)), config, sessions)
    client = TestClient(app, base_url=BASE)
    response = client.post('/api/ui/session', json={'ticket': sessions.ticket()['ticket']},
                           headers={'Origin': BASE})
    assert response.status_code == 200
    return client


def test_overview_shows_recent_project_activity_and_visible_candidates(tmp_path):
    from datetime import datetime, timedelta, timezone

    config = HubConfig.initialize(tmp_path / 'hub')
    now = datetime.now(timezone.utc)
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [])
        other = hub.create_project('B', [])
        recent = hub.create_topic(project, 'Recent candidate', [], state='provisional')
        old = hub.create_topic(project, 'Old topic', [])
        hidden = hub.create_topic(project, 'Hidden candidate', [], state='provisional')
        for index in range(12):
            age = timedelta(days=20 if index == 11 else 2, minutes=index)
            message = hub.add_message(project, f's-{index}', 'codex', 'u', 'user', 'Question',
                                      source='fixture', position=0, timestamp=(now - age).isoformat())
            topic = recent if index < 2 else old if index == 11 else hidden if index == 4 else None
            if topic:
                hub.link_messages(project, topic, [message])
        hub.add_message(other, 'foreign', 'codex', 'u', 'user', 'Private', source='fixture', position=0)
        with conversation_client(hub, config) as client:
            response = client.get('/api/ui/overview', params={'project_id': project})
            assert response.status_code == 200, response.text
            data = response.json()
            assert data['candidate_count'] == 1
            assert len(data['recent_conversations']) == 10
            assert len(data['daily_conversations']) == 7
            assert sum(day['session_count'] for day in data['daily_conversations']) == 11
            topic, = data['active_topics']
            assert (topic['id'], topic['session_count']) == (recent, 2)
            labels = {row['id']: row['topic_ids'] for row in data['recent_conversations']}
            assert labels['codex:s-0'] == labels['codex:s-1'] == [recent]
            assert labels['codex:s-4'] == []


def test_reopening_database_adds_message_to_topic_index(tmp_path):
    db_path = tmp_path / 'memory.sqlite3'
    with closing(HubStore(db_path)) as hub:
        hub.db.execute('DROP INDEX IF EXISTS links_message_topic')

    with closing(HubStore(db_path)) as hub:
        columns = [row['name'] for row in hub.db.execute('PRAGMA index_info(links_message_topic)')]
        assert columns == ['message_id', 'topic_id']


def test_handoff_browser_scope_and_settings(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    assert config.allow_agent_handoff_writes
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [])
        other = hub.create_project('B', [])
        record = hub.create_handoff(project, 'One handoff', 'Detail', ['Continue'], [], 'cursor')
        with conversation_client(hub, config) as client:
            headers = {'Origin': BASE, 'X-CSRF-Token': client.get('/api/ui/session').json()['csrf']}
            settings = {'action': 'handoff_settings', 'allow_agent_handoff_writes': False}
            assert client.post('/api/ui/action', json=settings).status_code == 403
            response = client.post('/api/ui/action', headers=headers, json=settings)
            assert response.status_code == 200 and not response.json()['allow_agent_handoff_writes']
            assert not HubConfig.load(config.data_dir).allow_agent_handoff_writes
            url = '/api/ui/handoffs'
            assert client.get(url, params={'project_id': other, 'handoff_id': record['id']}).status_code == 400
            detail = client.get(url, params={'project_id': project, 'handoff_id': record['id']}).json()
            assert detail['summary'] == 'Detail' and detail['next_steps'] == ['Continue']
            listing = client.get(url, params={'project_id': project, 'status': 'open'}).json()
            assert [item['id'] for item in listing['items']] == [record['id']]
            new = {'operation': 'create', 'project_id': project, 'title': 'Claude handoff',
                   'from_tool': 'codex', 'to_tool': 'claude'}
            assert client.post(url, json=new).status_code == 403
            response = client.post(url, headers=headers, json=new)
            assert response.status_code == 200, response.text
            hid = response.json()['id']
            request = {'operation': 'status', 'handoff_id': hid, 'project_id': project,
                       'expected_status': 'open', 'status': 'accepted'}
            assert client.post(url, headers=headers, json={**request, 'project_id': other}).status_code == 400
            assert client.post(url, headers=headers, json={**request, 'expected_status': None}).status_code == 400
            assert client.post(url, headers=headers, json=request).json()['status'] == 'accepted'
            completed = client.post(url, headers=headers, json={**request, 'expected_status': 'accepted', 'status': 'done'})
            assert completed.json()['status'] == 'done'
            assert client.post(url, headers=headers, json=request).json() == {**completed.json(), 'conflict': True}
            row, = client.get(url, params={'project_id': project, 'status': 'done'}).json()['items']
            assert (row['from_tool'], row['to_tool'], row['status']) == ('codex', 'claude', 'done')


def test_topic_metadata_filter_and_confirmation_actions(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [])
        other = hub.create_project('B', [])
        candidate = hub.create_topic(project, 'Candidate', ['alias'], state='provisional')
        target = hub.create_topic(project, 'Target', [], state='provisional')
        first = hub.add_message(project, 's1', 'codex', 'u', 'user', 'First question',
                                source='fixture', position=0, timestamp='2026-11-01')
        second = hub.add_message(project, 's2', 'cursor', 'u', 'user', 'Second question',
                                 source='fixture', position=0, timestamp='2026-11-02')
        hub.link_messages(project, candidate, [first, second])
        with conversation_client(hub, config) as client:
            url = '/api/ui/topics'
            headers = {'Origin': BASE, 'X-CSRF-Token': client.get('/api/ui/session').json()['csrf']}
            scope = {'project_id': project}
            matches = client.get(url, params={**scope, 'state': 'provisional'}).json()['items']
            topic, = matches
            assert topic['id'] == candidate and topic['session_count'] == 2
            assert topic['first_at'].startswith('2026-11-01')
            assert topic['last_at'].startswith('2026-11-02')
            assert topic['representative_question'] == 'Second question'
            assert client.get(url, params={'project_id': other, 'topic_id': candidate}).status_code == 400

            def action(kind, **fields):
                response = client.post('/api/ui/action', headers=headers,
                                       json={'action': kind, **scope, **fields})
                assert response.status_code == 200, response.text
                return response.json()

            action('topic_confirm', topic_id=candidate)
            action('topic_rename', topic_id=candidate, name='Renamed')
            confirmed = client.get(url, params={**scope, 'state': 'confirmed'}).json()['items']
            assert [(item['name'], item['aliases']) for item in confirmed] == [('Renamed', ['alias'])]
            action('topic_merge', source_topic_id=candidate, target_topic_id=target)
            item, = client.get(url, params={**scope, 'state': 'confirmed'}).json()['items']
            assert (item['id'], item['session_count']) == (target, 2)
            result = action('topic_link', topic_id=target, message_ids=[first])
            assert result['topic']['name'] == 'Target' and result['topic']['session_count'] == 2
            detail = client.get(url, params={**scope, 'topic_id': target}).json()
            assert detail['state'] == 'confirmed'
            fresh = hub.create_topic(project, 'Another confirmed topic', [])
            first_page = client.get(url, params={**scope, 'state': 'confirmed', 'limit': 1}).json()
            cursor = first_page['next_cursor']
            assert first_page['items'][0]['id'] == target and cursor
            assert client.get(url, params={**scope, 'state': 'provisional', 'cursor': cursor}).status_code == 400
            second_page = client.get(url, params={**scope, 'state': 'confirmed', 'cursor': cursor}).json()
            assert [item['id'] for item in second_page['items']] == [fresh]


def test_conversations_hide_and_paginate_subagents_within_the_project(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('A', [])
        other = hub.create_project('B', [])

        def add(session, key, text, project_id=project, role='user'):
            return hub.add_message(project_id, session, 'codex', key, role, text,
                                   source='fixture', position=0)

        add('main', 'one', '# AGENTS.md instructions\nInjected')
        add('main', 'two', '有效请求')
        add('main', 'three', 'Another reply', role='assistant')
        message = add('main', 'four', '有效追问')
        topic = hub.create_topic(project, 'Visible topic', [])
        hub.link_messages(project, topic, [message])
        candidate = hub.create_topic(project, 'Hidden candidate', [], state='provisional')
        hub.link_messages(project, candidate, [message], method='rule_candidate')

        for index in range(31):
            session = f'child-{index:02}'
            hub.note_session('codex', session, kind='subagent', parent_session='main')
            add(session, 'one', f'子任务 {index}')
        hub.note_session('codex', 'review', kind='guardian', parent_session='main')
        add('review', 'one', '审查')
        hub.note_session('codex', 'foreign', kind='subagent', parent_session='main')
        add('foreign', 'one', 'Other project', project_id=other)
        add('another-parent', 'one', 'Other parent', project_id=other)
        hub.note_session('codex', 'other-child', kind='subagent', parent_session='another-parent')
        add('other-child', 'one', 'Orphan in this project')

        with conversation_client(hub, config) as client:
            path = '/api/ui/conversations'
            params = {'project_id': project}
            page = client.get(path, params=params).json()
            (main,) = page['items']
            assert (main['id'], main['turns'], main['subagent_count']) == ('codex:main', 2, 31)
            assert main['topic_ids'] == [topic]
            assert main['topic_labels'] == [{'id': topic, 'name': 'Visible topic'}]
            filtered = client.get(path, params={**params, 'query': '有效追问'}).json()
            assert filtered['items'][0]['turns'] == 2
            included = client.get(path, params={**params, 'include_subagents': 'true'}).json()
            assert any(item['kind'] == 'guardian' for item in included['items'])
            children = {**params, 'parent_session_id': main['id'], 'snapshot': page['snapshot']}
            first = client.get(path, params=children).json()
            add('late-child', 'one', 'Later')
            hub.note_session('codex', 'late-child', kind='subagent', parent_session='main')
            second = client.get(path, params={**children, 'offset': first['next_offset']}).json()
            assert len(first['items']) == 30 and len(second['items']) == 1
            assert {item['id'] for item in [*first['items'], *second['items']]} == {
                f'codex:child-{index:02}' for index in range(31)
            }
            denied = client.get(path, params={**params, 'parent_session_id': 'codex:another-parent'})
            assert denied.status_code == 400

        from memory_hub.retrieval.web_queries import project_state

        state = next(item for item in project_state(hub, config.cursor_root) if item['id'] == project)
        assert (state['conversations'], state['turns']) == (35, 2)


@pytest.mark.parametrize('size', [0, 1, 30])
def test_conversation_metadata_queries_are_bounded_and_preserve_labels(tmp_path, size):
    from memory_hub.retrieval.text import event_time

    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('synthetic', [])
        other = hub.create_project('other', [])
        expected = {}
        instant = '2026-10-10T00:00:00Z'
        for i in range(size):
            session = f'session-{i:02d}'
            if i % 3 == 0:
                mid = hub.add_message(project, session, 'codex', 'one', 'user',
                                      '# AGENTS.md instructions\nIgnore this title',
                                      timestamp='invalid', source='synthetic', position=0)
                hub.db.execute('UPDATE messages SET collected_at=? WHERE id=?', (instant, mid))
                hub.add_message(project, session, 'codex', 'two', 'user', f'标题 {i}',
                                timestamp='2026-10-01', source='synthetic', position=1)
                title, count, latest = f'标题 {i}', 2, instant
            elif i % 3 == 1:
                hub.add_message(project, session, 'codex', 'one', 'tool', 'tool evidence',
                                timestamp=instant, source='synthetic', position=0)
                title, count, latest = '工具执行记录（1 次调用）', 1, instant
            else:
                a = hub.add_message(project, session, 'codex', 'one', 'user', f'标题 {i}',
                                    timestamp=instant, source='synthetic', position=0)
                alternate = '2026-10-10T08:00:00+08:00'
                b = hub.add_message(project, session, 'codex', 'two', 'assistant', 'reply',
                                    timestamp=alternate, source='synthetic', position=1)
                title, count, latest = f'标题 {i}', 2, instant if a < b else alternate
            expected[f'codex:{session}'] = (title, count, latest)
        hub.add_message(other, 'session-00', 'codex', 'foreign', 'user', 'PRIVATE',
                        timestamp='2099-01-01', source='synthetic', position=2)
        device = hub.local_device_id
        with conversation_client(hub, config) as client:
            statements = []
            hub.db.set_trace_callback(statements.append)
            try:
                response = client.get('/api/ui/conversations', params={'project_id': project})
            finally:
                hub.db.set_trace_callback(None)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['next_offset'] is None
        assert [item['id'] for item in result['items']] == sorted(expected)
        for item in result['items']:
            title, count, latest = expected[item['id']]
            assert item['preview'] == title
            assert item['messages'] == item['matched_messages'] == count
            assert item['latest_at'] == latest
            assert item['latest_event'] == event_time(instant, '')
            assert item['device_id'] == device and item['is_remote'] is False
        selects = [s for s in statements if s.lstrip().upper().startswith(('SELECT', 'WITH'))]
        assert len(selects) <= (7 if size else 3), selects


def test_conversation_batch_preserves_filtered_counts_and_snapshot_metadata(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as hub:
        project = hub.create_project('synthetic', [])
        other = hub.create_project('other', [])
        topic = hub.create_topic(project, 'selected topic', [])
        candidate = hub.create_topic(project, 'candidate topic', [], state='provisional')
        late_topic = hub.create_topic(project, 'future topic', [])
        peer = hub.add_message(other, 'peer', 'codex', 'peer', 'user', 'peer evidence',
                               timestamp='2026-10-20', source='synthetic', position=0)
        prelude = hub.add_message(project, 'chat', 'codex', 'one', 'user',
                                  '# AGENTS.md instructions\nrules', timestamp='invalid',
                                  source='synthetic', position=0)
        hub.db.execute('UPDATE messages SET collected_at=? WHERE id=?', ('2026-11-01', prelude))
        hub.add_message(project, 'chat', 'codex', 'two', 'user', '真正标题',
                        timestamp='2026-10-01', source='synthetic', position=1)
        match = hub.add_message(project, 'chat', 'codex', 'three', 'assistant', 'needle',
                                timestamp='2026-10-20', source='synthetic', position=2)
        hub.link_messages(project, topic, [match])
        hub.link_messages(project, candidate, [match])
        # An out-of-project link must not make the candidate visible.
        hub.db.execute('INSERT INTO links VALUES (?, ?, ?)', (candidate, peer, 'user'))
        snapshot = hub.db.execute('SELECT max(seq) FROM messages').fetchone()[0]
        future = hub.add_message(project, 'chat', 'codex', 'future', 'user', 'needle future',
                                 timestamp='2099-01-01', source='synthetic', position=3)
        hub.link_messages(project, topic, [future])
        hub.link_messages(project, late_topic, [future])
        with conversation_client(hub, config) as client:
            response = client.get('/api/ui/conversations', params={
                'project_id': project, 'query': 'needle', 'topic_id': topic, 'tool': 'codex',
                'device_id': hub.local_device_id, 'snapshot': snapshot})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['snapshot'] == snapshot and result['next_offset'] is None
        item, = result['items']
        assert item['matched_messages'] == 1 and item['messages'] == 4
        assert item['preview'] == '真正标题'
        assert item['latest_at'] == '2026-11-01'
        assert item['latest_seq'] == snapshot
        assert item['topic_ids'] == [topic]

def test_bootstrap_only_reads_project_index(tmp_path, monkeypatch):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as store:
        project = store.create_project('Example', [str(tmp_path / 'repo')])
    with TestClient(create_app(config), base_url=BASE) as client:
        assert client.get('/api/ui/bootstrap').status_code in (401, 403)
        login(client, config)
        monkeypatch.setattr('memory_hub.api.web.project_state', lambda *_: pytest.fail('full scan'))
        assert client.get('/api/ui/bootstrap').json() == {
            'projects': [{'id': project, 'name': 'Example', 'archived': False}],
            'ui_theme': config.ui_theme,
        }


def test_scan_and_diagnostic_pages_with_large_archive(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as store:
        pid = store.create_project('Target', [str(tmp_path)])
        for index in range(400):
            store.diagnostic(f'log-{index:03}', 'warning', 'x' * 2000,
                             project_ids=[pid] if index < 30 else [])
        assert len(json.dumps(store.status())) > 200000
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        auth = {'Authorization': 'Bearer ' + config.admin_token}
        response = client.post('/admin/action', json={'action': 'scan'}, headers=auth)
        assert response.json() == {'status': 'scanned'}
        for path in ['/admin/status', '/api/ui/state']:
            summary = client.get(path, headers=auth if path.startswith('/admin') else {}).json()
            assert summary['source_counts']['warning'] >= 400
            assert not any(item['source_id'].startswith('log-') for item in summary['sources'])
        url = '/api/ui/diagnostics?project_id=' + pid
        first = client.get(url).json()
        last = client.get(url + '&offset=25').json()
        assert first['has_more'] and not last['has_more']
        assert len(first['sources']) == 25
        assert [row['source_id'] for row in last['sources']] == [f'log-{i:03}' for i in range(25, 30)]
        assert client.get(url + '&limit=500').status_code == 400


def test_messages_endpoint_role_filtering_and_tool_only_session(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with closing(HubStore(config.db_path)) as store:
        pid = store.create_project('Reader', [str(tmp_path)])
        other = store.create_project('Other', [])
        store.add_message(pid, 'chat', 'codex', 'u1', 'user', 'hello', source='fixture', position=0)
        for i in range(35):
            store.add_message(pid, 'chat', 'codex', f't{i}', 'tool', 'log ' * 200,
                              source='fixture', position=1 + i)
        store.add_message(pid, 'chat', 'codex', 'a1', 'assistant', 'world', source='fixture', position=40)
        store.add_message(pid, 'tool-only', 'codex', 't0', 'tool', 'only tool', source='fixture', position=0)
        store.add_message(other, 'foreign', 'codex', 'u0', 'user', 'secret', source='fixture', position=0)
    with TestClient(create_app(config), base_url=BASE) as client:
        login(client, config)
        resp = client.get('/api/ui/messages', params={
            'project_id': pid, 'session_id': 'codex:chat', 'roles': 'user,assistant',
        })
        assert resp.status_code == 200
        body = resp.json()
        assert [(m['role'], m['text']) for m in body['items']] == [('user', 'hello'), ('assistant', 'world')]
        assert body['next_cursor'] is None

        tool_only = client.get('/api/ui/messages', params={
            'project_id': pid, 'session_id': 'codex:tool-only', 'roles': 'user,assistant',
        })
        assert tool_only.status_code == 200
        assert tool_only.json()['items'] == [] and tool_only.json()['next_cursor'] is None
        assert tool_only.json()['archived'] is False

        assert client.get('/api/ui/messages', params={
            'project_id': pid, 'session_id': 'codex:chat', 'roles': 'invalid',
        }).status_code == 400
        assert client.get('/api/ui/messages', params={
            'project_id': pid, 'session_id': 'codex:foreign', 'roles': 'user,assistant',
        }).status_code == 400
        assert client.get('/api/ui/messages', params={
            'project_id': pid, 'session_id': 'codex:chat', 'roles': ' , ',
        }).status_code == 400

