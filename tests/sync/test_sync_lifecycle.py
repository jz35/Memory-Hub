from types import SimpleNamespace

from starlette.testclient import TestClient
import memory_hub.api.app as server
from memory_hub.config import HubConfig
from memory_hub.api.app import create_app


def test_sync_disabled_by_default_and_requires_admin(tmp_path):
    config = HubConfig.initialize(tmp_path/'hub')
    with TestClient(create_app(config), base_url='http://127.0.0.1:8765') as client:
        response = client.post('/admin/action', json={'action':'sync_status'})
        assert response.status_code == 401
        client.headers['Authorization'] = 'Bearer '+config.admin_token
        assert client.post('/admin/action', json={'action':'sync_status'}).json()['state'] == 'disabled'
        assert client.post('/admin/action', json={'action':'sync_run'}).json()['state'] == 'disabled'
        assert client.get('/admin/status').json()['sync']['state'] == 'disabled'


def test_sync_worker_stops_before_transport_and_database_close(tmp_path, monkeypatch):
    events = []
    class FakeClient:
        def __init__(self, hub, *args, **kwargs):
            self.hub = hub
        def status(self):
            return {'state':'idle'}
        async def aclose(self):
            assert self.hub.db.execute('SELECT 1').fetchone()[0] == 1
            events.append('close')
    class FakeWorker:
        def __init__(self, client):
            self.client = client
        def start(self):
            events.append('start')
        async def stop(self):
            events.append('stop')
        async def sync_now(self):
            events.append('run')
    settings = SimpleNamespace(enabled=True, base_url='https://sync.invalid', token='secret', allow_loopback_http=False)
    monkeypatch.setattr(server, 'SyncClient', FakeClient)
    monkeypatch.setattr(server, 'SyncSettings', SimpleNamespace(load=lambda directory:settings))
    monkeypatch.setattr(server, 'SyncWorker', FakeWorker)
    config = HubConfig.initialize(tmp_path/'hub')
    with TestClient(create_app(config), base_url='http://127.0.0.1:8765') as client:
        client.headers['Authorization'] = 'Bearer '+config.admin_token
        assert client.post('/admin/action', json={'action':'sync_run'}).json()['state'] == 'idle'
        assert 'secret' not in client.get('/admin/status').text
    assert events == ['start', 'run', 'stop', 'close']


def test_invalid_optional_sync_configuration_does_not_block_local_service(tmp_path, monkeypatch):
    def invalid(directory):
        raise ValueError('secret should not be returned')
    monkeypatch.setattr(server, 'SyncClient', None)
    monkeypatch.setattr(server, 'SyncSettings', SimpleNamespace(load=invalid))
    monkeypatch.setattr(server, 'SyncWorker', None)
    config = HubConfig.initialize(tmp_path/'hub')
    with TestClient(create_app(config), base_url='http://127.0.0.1:8765') as client:
        assert client.get('/health').status_code == 200
        client.headers['Authorization'] = 'Bearer '+config.admin_token
        response = client.post('/admin/action', json={'action':'sync_status'})
        assert response.json() == {'state':'configuration_error'}
        assert 'secret' not in response.text
