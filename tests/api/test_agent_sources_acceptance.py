import json
from contextlib import closing

from starlette.testclient import TestClient

from memory_hub.api.app import create_app
from memory_hub.config import HubConfig
from memory_hub.storage import migrations
from memory_hub.storage.store import HubStore

from .test_web import BASE, login


def test_import_requires_browser_authorization_and_binds_preview_to_project(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    projects = [tmp_path / 'first', tmp_path / 'second']
    log_root = tmp_path / 'logs'
    log_root.mkdir()
    for directory in projects:
        directory.mkdir()
    record = {'sid': 'one', 'role': 'usr', 'text': 'private fixture body'}
    (log_root / 'sample.jsonl').write_text(''.join(
        json.dumps({**record, 'cwd': str(directory)}) + '\n' for directory in projects
    ), encoding='utf-8')
    with closing(HubStore(config.db_path)) as store:
        first, second = [store.create_project(directory.name, [str(directory)]) for directory in projects]

    path = '/api/ui/agent-sources'
    spec = {
        'version': 1, 'name': 'Fixture Agent', 'project_path': str(projects[0]),
        'source': {'format': 'jsonl', 'root': str(log_root), 'routing': 'cwd'},
        'fields': {'session_id': 'sid', 'role': 'role', 'text': 'text', 'cwd': 'cwd'},
        'roles': {'usr': 'user'},
    }
    preview_request = {'operation': 'preview', 'project_id': first, 'spec': spec}
    with TestClient(create_app(config), base_url=BASE) as client:
        assert client.post(path, json=preview_request, headers={'Origin': BASE}).status_code == 401
        headers, _ = login(client, config)
        assert client.post(path, json=preview_request, headers={'Origin': BASE}).status_code == 403
        assert client.post(path, json=preview_request, headers={**headers, 'Origin': 'http://foreign.test'}).status_code == 403
        assert client.post(path, json=preview_request, headers={**headers, 'Host': 'foreign.test'}).status_code == 403
        assert client.post(path, json={**preview_request, 'spec': {**spec, 'padding': 'x' * 32768}},
                           headers=headers).status_code == 400

        preview = client.post(path, json=preview_request, headers=headers)
        assert preview.status_code == 200, preview.text
        assert record['text'] not in preview.text
        assert preview.json()['matched_messages'] == 1
        enable = {**preview_request, 'operation': 'enable', 'preview_token': preview.json()['preview_token']}
        assert client.post(path, json={**enable, 'project_id': second, 'spec': {
            **spec, 'project_path': str(projects[1]),
        }}, headers=headers).status_code == 400
        assert client.post(path, json={**enable, 'spec': {**spec, 'name': 'Edited Agent'}}, headers=headers).status_code == 400
        assert client.get('/api/ui/state').json()['discovery'] == []

        response = client.post(path, json=enable, headers=headers)
        assert response.status_code == 200, response.text
        agent = response.json()
        assert agent['project_id'] == first
        again = client.post(path, json=enable, headers=headers)
        assert again.status_code == 200, again.text
        assert again.json()['id'] == agent['id']
        state = client.get('/api/ui/state').json()
        assert state['agent_labels'][agent['tool']] == spec['name']
        assert [source['id'] for source in state['discovery']] == [agent['id']]


def test_custom_sources_migration_preserves_an_existing_v13_library(tmp_path, monkeypatch):
    path = tmp_path / 'legacy.sqlite3'
    with monkeypatch.context() as old_schema:
        old_schema.setattr(migrations, 'SCHEMA_VERSION', 13)
        with closing(HubStore(path)) as legacy:
            project = legacy.create_project('Existing project', [])
            legacy.add_message(project, 'session', 'codex', 'first', 'user', 'legacy conversation',
                               source='fixture', position=0)
            assert legacy.db.execute('PRAGMA user_version').fetchone()[0] == 13
    with closing(HubStore(path)) as upgraded:
        assert upgraded.db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        assert upgraded.export(project)['messages'][0]['text'] == 'legacy conversation'
        assert upgraded.db.execute('SELECT COUNT(*) FROM custom_agents').fetchone()[0] == 0
    assert len(list(tmp_path.glob('pre-v14-*.sqlite3'))) == 1
