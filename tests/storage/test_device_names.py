from contextlib import closing

import httpx
import pytest
from starlette.testclient import TestClient

from memory_hub.config import HubConfig
from memory_hub.api.app import create_app
from memory_hub.storage.store import HubStore
from memory_hub.sync_server.app import create_app as cloud_app
from memory_hub.sync_server.store import ServerStore
from ..api.test_web import BASE, login
from ..sync.test_sync_client import device, write


def test_device_names_are_account_scoped_and_do_not_change_identity(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud, TestClient(cloud_app(cloud)) as http:
        a = cloud.enroll(cloud.create_pairing('one'), 'windows')
        cloud.enroll(cloud.create_pairing('one'), 'mac')
        outsider = cloud.enroll(cloud.create_pairing('two'), 'other')
        headers = {'Authorization': 'Bearer ' + a['token']}
        assert http.get('/v1/devices').status_code == 401
        renamed = http.post('/v1/devices/name', headers=headers,
                            json={'device_id': 'mac', 'name': '  我的 MacBook  '})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json() == {'device_id': 'mac', 'name': '我的 MacBook'}
        profiles = http.get('/v1/devices', headers=headers).json()['devices']
        assert {p['device_id'] for p in profiles} == {'windows', 'mac'}
        assert next(p for p in profiles if p['device_id'] == 'mac')['name'] == '我的 MacBook'
        assert not any(a['token'] in str(p) for p in profiles)
        assert http.post('/v1/devices/name', headers=headers,
                         json={'device_id': outsider['device_id'], 'name': 'No'}).status_code == 403
        for name in ('', '   ', 'a' * 65, 'bad\nname', 42):
            assert http.post('/v1/devices/name', headers=headers,
                             json={'device_id': 'mac', 'name': name}).status_code == 400
        assert cloud.authenticate(a['token'])['id'] == 'windows'


@pytest.mark.asyncio
async def test_offline_rename_survives_restart_and_reaches_both_devices(tmp_path):
    from memory_hub.sync.devices import device_profiles, rename_device
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            write(a, pa)
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).error is None
            aid, bid = a.local_device_id, b.local_device_id
            rename_device(a, aid, 'Windows 台式机')
            rename_device(a, bid, 'MacBook')
            assert any(p['pending'] for p in device_profiles(a))
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).error is None
            for hub in (a, b):
                names = {p['device_id']: p['name'] for p in device_profiles(hub)}
                assert names[aid] == 'Windows 台式机'
                assert names[bid] == 'MacBook'
                assert not any(p['pending'] for p in device_profiles(hub))
            assert b.db.execute('SELECT count(*) FROM messages WHERE project_id=?', (pb,)).fetchone()[0] == 1
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()
    with closing(HubStore(tmp_path / 'a' / 'hub.db')) as reopened:
        assert reopened.local_device_id == aid
        assert {p['device_id']: p['name'] for p in device_profiles(reopened)}[bid] == 'MacBook'


def test_rename_without_server_is_persisted_and_requires_browser_csrf(tmp_path):
    config = HubConfig.initialize(tmp_path / 'hub')
    with TestClient(create_app(config), base_url=BASE) as ui:
        headers, _ = login(ui, config)
        before = ui.get('/api/ui/sync').json()
        body = {'operation': 'rename_device', 'device_id': before['device_id'], 'name': '学习电脑'}
        assert ui.post('/api/ui/sync', json=body).status_code == 403
        renamed = ui.post('/api/ui/sync', headers=headers, json=body)
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()['device_id'] == before['device_id']
        assert renamed.json()['devices'][0]['name'] == '学习电脑'
        state = ui.get('/api/ui/state').json()
        assert state['device_names'][before['device_id']] == '学习电脑'
    with TestClient(create_app(config), base_url=BASE) as ui:
        login(ui, config)
        assert ui.get('/api/ui/sync').json()['devices'][0]['name'] == '学习电脑'


@pytest.mark.asyncio
async def test_remote_name_wins_over_automatic_default_on_first_sync(tmp_path):
    from memory_hub.sync.devices import device_profiles, rename_device
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, _, ca = await device(tmp_path, cloud, 'a')
        b, _, cb = await device(tmp_path, cloud, 'b')
        try:
            assert (await ca.sync_once()).error is None
            rename_device(a, b.local_device_id, '旅行用 MacBook')
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).error is None
            assert next(p for p in device_profiles(b) if p['is_local'])['name'] == '旅行用 MacBook'
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_old_server_leaves_names_pending_without_blocking_messages(tmp_path):
    from memory_hub.sync.devices import device_profiles, rename_device
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        transport = httpx.ASGITransport(app=cloud_app(cloud))
        async def old_server(request):
            response = await transport.handle_async_request(request)
            if request.url.path == '/v1/sync/status':
                import json
                value = json.loads(await response.aread())
                value.pop('device_names', None)
                return httpx.Response(200, json=value)
            assert request.url.path not in ('/v1/devices', '/v1/devices/name')
            return response
        a, pa, ca = await device(tmp_path, cloud, 'a', httpx.MockTransport(old_server))
        try:
            rename_device(a, a.local_device_id, '离线电脑')
            write(a, pa)
            result = await ca.sync_once()
            assert result.error is None and result.uploaded == 2
            assert ca.device_names_supported is False
            assert next(p for p in device_profiles(a) if p['is_local'])['pending']
        finally:
            await ca.aclose()
            a.close()


def test_upgrade_from_v6_keeps_records_and_device_identity(tmp_path):
    import sqlite3
    from memory_hub.storage.migrations import SCHEMA_VERSION

    path = tmp_path / 'hub.db'
    with closing(HubStore(path)) as hub:
        pid = hub.create_project('Existing', [])
        mid = hub.add_message(pid, 'session', 'codex', '1', 'user', 'existing record', source='test', position=0)
        identity = hub.local_device_id
        hub.db.execute('DROP TABLE message_chunks')
        hub.db.execute('DROP TABLE device_names')
        hub.db.execute('PRAGMA user_version=6')
    with closing(HubStore(path)) as hub:
        assert hub.local_device_id == identity
        assert hub.db.execute('SELECT id FROM messages').fetchone()[0] == mid
        assert hub.db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    backups = list(tmp_path.glob('pre-v07-*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute('PRAGMA user_version').fetchone()[0] == 6


def test_restore_accepts_pre_name_server_backup_and_keeps_latest_names(tmp_path):
    import sqlite3
    path, backup = tmp_path / 'cloud.db', tmp_path / 'backup.db'
    with ServerStore(path) as cloud:
        enrolled = cloud.enroll(cloud.create_pairing('test'), 'desktop')
        cloud.backup(backup)
        with sqlite3.connect(backup) as old:
            old.execute('DROP TABLE device_names')
        with cloud.transaction():
            cloud.rename_device(cloud.authenticate(enrolled['token']), 'desktop', '重命名后的电脑')
    ServerStore.restore(path, backup)
    with ServerStore(path) as cloud:
        device = cloud.authenticate(enrolled['token'])
        assert cloud.device_profiles(device)['devices'] == [{'device_id': 'desktop', 'name': '重命名后的电脑'}]
