import pytest
from contextlib import closing

import httpx
from starlette.testclient import TestClient

from memory_hub.config import HubConfig
from memory_hub.api.app import create_app
from memory_hub.storage.store import HubStore
from memory_hub.sync.client import SyncClient, SyncSettings
from memory_hub.sync_server.app import create_app as cloud_app
from memory_hub.sync_server.store import ServerStore
from .test_web import BASE, login


def test_browser_content_version_tracks_committed_messages_not_diagnostics(tmp_path):
    config = HubConfig.initialize(tmp_path/'hub')
    with closing(HubStore(config.db_path)) as writer:
        project = writer.create_project('background updates', [])
        with TestClient(create_app(config), base_url=BASE) as ui:
            login(ui, config)
            def state():
                return next(p for p in ui.get('/api/ui/state').json()['projects'] if p['id'] == project)
            empty = state()['content_version']
            message = writer.add_message(project, 'background', 'codex', 'one', 'user',
                                         'background original', source='synthetic', position=0)
            appended = state()
            assert appended['messages'] == 1 and appended['content_version'] != empty
            writer.diagnostic('synthetic', 'ok', 'checkpoint changed')
            assert state()['content_version'] == appended['content_version']
            writer.add_message(project, 'background', 'codex', 'one', 'user',
                               'background revised', source='synthetic', position=0)
            revised = state()
            assert revised['messages'] == 1 and revised['content_version'] != appended['content_version']
            with pytest.raises(RuntimeError, match='rollback'):
                with writer.transaction():
                    writer.add_message(project, 'background', 'codex', 'one', 'user',
                                       'uncommitted', source='synthetic', position=0)
                    raise RuntimeError('rollback')
            assert state()['content_version'] == revised['content_version']
            writer.delete_messages(project, [message])
            deleted = state()
            assert deleted['messages'] == 0 and deleted['content_version'] != revised['content_version']


def test_sync_settings_require_browser_auth_and_csrf(tmp_path):
    config = HubConfig.initialize(tmp_path/'hub')
    with TestClient(create_app(config), base_url=BASE) as ui:
        assert ui.get('/api/ui/sync').status_code == 401
        headers, _ = login(ui, config)
        assert ui.get('/api/ui/sync').json()['state'] == 'disabled'
        assert ui.post('/api/ui/sync', json={'operation': 'pause'}).status_code == 403
        bad = ui.post('/api/ui/sync', headers=headers, json={
            'operation': 'connect', 'base_url': 'http://external.invalid', 'code': 'PRIVATE-CODE'})
        assert bad.status_code == 400
        assert 'PRIVATE-CODE' not in bad.text
        assert not (config.data_dir/'sync.token').exists()


def test_pair_preview_enable_pause_restart_and_project_conflict(tmp_path, monkeypatch):
    config = HubConfig.initialize(tmp_path/'hub')
    with closing(HubStore(config.db_path)) as hub:
        pid = hub.create_project('P', [str(tmp_path/'project')])
        other = hub.create_project('Other', [])
        hub.add_message(pid, 's', 'codex', '1', 'user', '人工历史', source='synthetic', position=0)
    with ServerStore(tmp_path/'cloud.db') as cloud:
        original = SyncClient.__init__
        def local_transport(self, *args, **kwargs):
            kwargs['http'] = httpx.AsyncClient(transport=httpx.ASGITransport(app=cloud_app(cloud)))
            original(self, *args, **kwargs)
        monkeypatch.setattr(SyncClient, '__init__', local_transport)
        with TestClient(create_app(config), base_url=BASE) as ui:
            headers, _ = login(ui, config)
            def post(**body):
                return ui.post('/api/ui/sync', headers=headers, json=body)
            connected = post(operation='connect', base_url='https://synthetic.invalid', code=cloud.create_pairing('test'))
            assert connected.status_code == 200, connected.text
            value = connected.json()
            assert value['state'] == 'ready'
            assert not any(p['sync_enabled'] for p in value['projects'])
            token = SyncSettings.load(config.data_dir).token
            assert token not in connected.text
            preview = post(operation='preview', project_id=pid, root_id='personal', relative_path='project')
            assert preview.status_code == 200, preview.text
            plan = preview.json()
            assert plan['messages'] == 1 and plan['estimated_bytes'] > 0
            assert post(operation='enable', preview_id=plan['preview_id'], include_history=False).status_code == 400
            enabled = post(operation='enable', preview_id=plan['preview_id'], include_history=False, confirm=True)
            assert enabled.status_code == 200, enabled.text
            assert post(operation='run').json()['pending'] == 0
            assert cloud.db.execute('SELECT count(*) FROM operations').fetchone()[0] == 0
            conflict = post(operation='preview', project_id=other, root_id='personal', relative_path='project')
            assert conflict.status_code == 400
            assert post(operation='pause_project', project_id=pid).status_code == 200
            assert not next(p for p in ui.get('/api/ui/sync').json()['projects'] if p['id'] == pid)['sync_enabled']
            assert post(operation='resume_project', project_id=pid).status_code == 200
            assert post(operation='pause').json()['state'] == 'paused'
            assert token not in ui.get('/api/ui/sync').text
        app = create_app(config)
        with TestClient(app, base_url=BASE) as ui:
            headers, _ = login(ui, config)
            assert ui.get('/api/ui/sync').json()['state'] == 'paused'
            resumed = ui.post('/api/ui/sync', headers=headers, json={'operation': 'resume'})
            assert resumed.status_code == 200
            assert resumed.json()['state'] == 'ready'
            sync = app.app.state.runtime.sync
            worker, client = sync.worker, sync.client
            assert worker.task is not None and not client.http.is_closed
        assert worker.task is None
        assert client.http.is_closed


def test_remote_conversation_device_filter_and_event_order(tmp_path):
    from memory_hub.sync.identity import SyncIdentity
    from memory_hub.sync.store import SyncStore
    config = HubConfig.initialize(tmp_path/'hub')
    with closing(HubStore(tmp_path/'remote'/'hub.db')) as a, closing(HubStore(config.db_path)) as b:
        pa, pb = a.create_project('remote', []), b.create_project('local', [])
        SyncIdentity(a).bind_project(pa, 'global')
        SyncIdentity(b).bind_project(pb, 'global')
        local_device, remote_device = SyncIdentity(b).device_id, SyncIdentity(a).device_id
        b.add_message(pb, 'new', 'codex', '1', 'user', 'new event', source='synthetic', position=0,
                      timestamp='invalid')
        b.db.execute("UPDATE messages SET collected_at='2026-10-01T00:00:00Z'")
        b.db.commit()
        a.add_message(pa, 'old', 'cursor', '1', 'tool', 'old event', source='synthetic', position=0,
                      timestamp='2020-01-01T00:00:00Z', evidence={'call_id': 'one'})
        SyncStore(b).apply_batch(SyncStore(a).pending(100), '1')
    with TestClient(create_app(config), base_url=BASE) as ui:
        login(ui, config)
        rows = ui.get('/api/ui/conversations', params={'project_id': pb}).json()['items']
        assert [r['device_id'] for r in rows] == [local_device, remote_device]
        assert rows[0]['latest_at'] == '2026-10-01T00:00:00Z'
        filtered = ui.get('/api/ui/conversations', params={'project_id': pb, 'device_id': remote_device}).json()['items']
        assert len(filtered) == 1 and filtered[0]['is_remote']
        assert ui.get('/api/ui/conversations', params={'project_id': pb, 'device_id': 'unknown'}).json()['items'] == []


@pytest.mark.parametrize("failure", ["unauthorized", "network", "timeout"])
def test_failed_pairing_can_retry_another_url_without_poisoning_cursor(tmp_path, monkeypatch, failure):
    config = HubConfig.initialize(tmp_path/'hub')
    original = SyncClient.__init__
    def disconnected(self, *args, **kwargs):
        async def respond(request):
            if failure == 'network':
                raise httpx.ConnectError('REMOTE-SECRET', request=request)
            if failure == 'timeout':
                raise httpx.ReadTimeout('REMOTE-SECRET', request=request)
            return httpx.Response(401, json={'detail': 'REMOTE-SECRET'})
        kwargs['http'] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        original(self, *args, **kwargs)
    monkeypatch.setattr(SyncClient, '__init__', disconnected)
    with TestClient(create_app(config), base_url=BASE) as ui:
        headers, _ = login(ui, config)
        failed = ui.post('/api/ui/sync', headers=headers, json={
            'operation': 'connect', 'base_url': 'https://first.invalid', 'code': 'PRIVATE'})
        assert failed.status_code == 400 and 'REMOTE-SECRET' not in failed.text and 'PRIVATE' not in failed.text
        with closing(HubStore(config.db_path)) as hub:
            assert hub.db.execute('SELECT body FROM sync_client_state').fetchone() is None


def test_preexisting_identity_binding_cannot_skip_history_confirmation(tmp_path, monkeypatch):
    from memory_hub.sync.identity import SyncIdentity
    config = HubConfig.initialize(tmp_path/'hub')
    with closing(HubStore(config.db_path)) as hub:
        pid = hub.create_project('P', [])
        SyncIdentity(hub).bind_project(pid, 'global')
    with ServerStore(tmp_path/'cloud.db') as cloud:
        original = SyncClient.__init__
        def local_transport(self, *args, **kwargs):
            kwargs['http'] = httpx.AsyncClient(transport=httpx.ASGITransport(app=cloud_app(cloud)))
            original(self, *args, **kwargs)
        monkeypatch.setattr(SyncClient, '__init__', local_transport)
        with TestClient(create_app(config), base_url=BASE) as ui:
            headers, _ = login(ui, config)
            ui.post('/api/ui/sync', headers=headers, json={
                'operation':'connect', 'base_url':'https://synthetic.invalid', 'code':cloud.create_pairing('test')})
            result = ui.post('/api/ui/sync', headers=headers, json={'operation':'resume_project','project_id':pid})
            assert result.status_code == 400
