import json
from uuid import uuid4

import pytest
from starlette.testclient import TestClient


def server(tmp_path):
    from memory_hub.sync_server.store import ServerStore
    from memory_hub.sync_server.app import create_app
    store = ServerStore(tmp_path / 'cloud.db')
    return store, TestClient(create_app(store))


def test_server_hot_queries_use_persistent_indexes_after_reopen(tmp_path):
    from memory_hub.sync_server.store import ServerStore

    path = tmp_path / 'indexed.db'
    queries = {
        'entity cleanup': ("UPDATE operations SET body=NULL WHERE entity=? AND body IS NOT NULL", ('entity',)),
        'account pull': ("SELECT seq,id FROM operations WHERE account=? AND seq>? AND body IS NOT NULL "
                         "ORDER BY seq LIMIT 101", ('account', 0)),
        'upload entity': ("SELECT id FROM uploads WHERE entity=?", ('entity',)),
        'upload quota': ("SELECT sum(size) FROM uploads WHERE device=? AND op_id IS NULL", ('device',)),
    }
    with ServerStore(path) as store:
        epoch = store.epoch
        store.db.execute("INSERT INTO operations(id,account,project,entity,digest,body) "
                         "VALUES('receipt','account','project','entity','digest',X'7B7D')")
        for index in ('operations_entity', 'operations_account_seq', 'uploads_entity', 'uploads_device'):
            store.db.execute('DROP INDEX IF EXISTS ' + index)
    for _ in range(2):
        with ServerStore(path) as store:
            assert store.epoch == epoch
            assert store.db.execute('SELECT id FROM operations').fetchone()[0] == 'receipt'
            for name, (sql, args) in queries.items():
                plan = [row[3] for row in store.db.execute('EXPLAIN QUERY PLAN '+sql, args)]
                assert any('USING INDEX' in line and 'SEARCH' in line for line in plan), (name, plan)
                assert not any('SCAN ' in line for line in plan), (name, plan)


def enroll(store, client, account='a', projects=None):
    code = store.create_pairing(account, projects=projects)
    device = str(uuid4())
    r = client.post('/v1/devices/enroll', json={'code': code, 'device_id': device})
    assert r.status_code == 200, r.text
    return device, {'Authorization': 'Bearer ' + r.json()['token']}


def project(client, headers, path='repo'):
    r = client.post('/v1/projects/resolve', headers=headers,
                    json={'root_id': 'root', 'relative_path': path})
    assert r.status_code == 200, r.text
    return r.json()['global_project_id']


def op(device, project, entity='session', kind='session.upsert', revision=1, **payload):
    return dict(protocol_version=1, op_id=str(uuid4()), device_id=device,
                global_project_id=project, entity_id=entity, kind=kind,
                revision=revision, payload=payload or {'tool': 'codex'})


def push(client, headers, ops):
    return client.post('/v1/sync/push', headers=headers, json={'operations': ops})


def test_archive_feed_keeps_original_pull_compatible_and_scoped(tmp_path):
    from hashlib import sha256

    store, c = server(tmp_path)
    with store, c:
        device, headers = enroll(store, c)
        pid = project(c, headers)
        _, scoped = enroll(store, c, projects=[project(c, headers, 'other')])
        pull = '/v1/sync/pull'
        archive_pull = pull + '?stream=archives'
        assert c.get('/v1/sync/status', headers=headers).json().get('archive_states') is True
        session = op(device, pid)
        assert push(c, headers, [session]).status_code == 200
        cursor = c.get(pull, headers=headers).json()['cursor']
        entity = 'archive:' + sha256(json.dumps([pid, None]).encode()).hexdigest()
        archive = op(device, pid, entity, 'archive.set', archived=True, session_id=None)
        assert push(c, headers, [archive]).status_code == 200
        assert push(c, headers, [archive]).status_code == 200
        assert c.get(pull, params={'cursor': cursor}, headers=headers).json()['operations'] == []
        assert c.get(pull, headers=headers).json()['operations'] == [session]
        assert c.get(archive_pull, headers=headers).json()['operations'] == [archive]
        assert c.get(archive_pull, headers=scoped).json()['operations'] == []


def test_disk_pressure_rejects_uploads_but_allows_pull_and_retry(tmp_path, monkeypatch, caplog):
    from types import SimpleNamespace
    from memory_hub.sync_server import app

    usage = SimpleNamespace(used=74, total=100)
    monkeypatch.setattr(app, 'disk_usage', lambda path: usage)
    store, c = server(tmp_path)
    with store, c:
        device, headers = enroll(store, c)
        operation = op(device, project(c, headers))
        status = '/v1/sync/status'
        assert c.get(status, headers=headers).json()['disk_state'] == 'normal'
        usage.used = 75
        assert c.get(status, headers=headers).json()['disk_state'] == 'warning'
        assert '75.0%' in caplog.text
        usage.used = 90
        assert push(c, headers, [operation]).status_code == 507
        assert c.post('/v1/uploads', headers=headers, json={}).status_code == 507
        assert c.put('/v1/uploads/id/chunks/0', headers=headers, content=b'x').status_code == 507
        assert c.post('/v1/uploads/id/commit', headers=headers).status_code == 507
        assert c.get('/v1/sync/pull', headers=headers).json()['operations'] == []
        usage.used = 89
        assert push(c, headers, [operation]).json()['acknowledged'] == [operation['op_id']]


def test_pairing_single_use_expired_revoked(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        code = store.create_pairing('a')
        body = {'code': code, 'device_id': str(uuid4())}
        r = c.post('/v1/devices/enroll', json=body)
        assert r.status_code == 200
        assert c.post('/v1/devices/enroll', json=body).status_code == 401
        h = {'Authorization': 'Bearer ' + r.json()['token']}
        assert c.get('/v1/sync/status', headers=h).status_code == 200
        store.revoke(body['device_id'])
        assert c.get('/v1/sync/status', headers=h).status_code == 401
        assert c.get('/v1/sync/status').status_code == 401
        expired = store.create_pairing('a', ttl=0)
        assert c.post('/v1/devices/enroll', json={**body, 'code': expired}).status_code == 401


def test_scope_registry_owner_atomic_idempotency_and_pagination(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        assert project(c, h) == p
        other, oh = enroll(store, c, 'b')
        assert project(c, oh) != p
        a = op(d, p)
        assert push(c, h, [a]).status_code == 200
        assert push(c, h, [a]).json()['acknowledged'] == [a['op_id']]
        assert push(c, h, [{**a, 'revision': 2}]).status_code == 409
        b = op(d, p, 'second')
        assert push(c, h, [b, {**a, 'revision': 2}]).status_code == 409
        assert len(c.get('/v1/sync/pull', headers=h).json()['operations']) == 1
        assert push(c, oh, [op(other, p)]).status_code == 403
        assert push(c, h, [op(other, p)]).status_code == 403
        rd, rh = enroll(store, c, projects=[p])
        assert push(c, rh, [op(rd, p)]).status_code == 409
        p2 = project(c, h, 'second')
        assert push(c, rh, [op(rd, p2)]).status_code == 403
        assert push(c, h, [b]).status_code == 200
        first = c.get('/v1/sync/pull?limit=1', headers=h).json()
        assert first['has_more'] and first['operations'] == [a]
        second = c.get('/v1/sync/pull', params={'cursor': first['cursor']}, headers=h).json()
        assert second['operations'] == [b] and not second['has_more']
        assert c.get('/v1/sync/pull', headers=oh).json()['operations'] == []
        assert c.get('/v1/sync/pull?cursor=wrong:1', headers=h).status_code == 409
        assert c.get('/v1/sync/pull?limit=101', headers=h).status_code == 400
        assert c.post('/v1/sync/push', headers=h, content=b'x' * (1024*1024+1)).status_code == 413
        assert c.post('/v1/sync/push', headers=h, content='[]').status_code == 400


def message(d, p, text='private artificial output', revision=1):
    return op(d, p, 'message', 'message.upsert', revision,
              session_id='session', role='tool', text=text, timestamp=None,
              collected_at='2026-10-31', source='synthetic', position=0, order=1,
              evidence={'call_id': 'one'})


def test_delete_purges_history_receipts_and_local_interoperability(tmp_path):
    from memory_hub.storage.store import HubStore
    from memory_hub.sync.identity import SyncIdentity
    from memory_hub.sync.store import SyncStore
    from memory_hub.sync.protocol import SyncOperation
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        rd, rh = enroll(store, c)
        original = [op(d, p), message(d, p)]
        assert push(c, h, original).status_code == 200
        hub = HubStore(tmp_path/'local'/'hub.db')
        try:
            pid = hub.create_project('artificial', [])
            SyncIdentity(hub).bind_project(pid, p)
            local = SyncStore(hub)
            page = c.get('/v1/sync/pull', headers=h).json()
            local.apply_batch([SyncOperation(**o) for o in page['operations']], page['cursor'])
            deletion = op(rd, p, 'message', 'message.delete', 1)
            deletion['payload'] = {}
            assert push(c, rh, [deletion]).status_code == 200
            assert push(c, h, original).status_code == 200
            assert push(c, h, [message(d, p, 'offline revision', 9)]).status_code == 200
            page = c.get('/v1/sync/pull', headers=h).json()
            assert [o['kind'] for o in page['operations']] == ['session.upsert', 'message.delete']
            local.apply_batch([SyncOperation(**o) for o in page['operations']], page['cursor'])
            assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
            assert b'private artificial output' not in store.path.read_bytes()
            assert b'offline revision' not in store.path.read_bytes()
        finally:
            hub.close()


def test_message_validation_owner_revision_and_session_scope(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        assert push(c, h, [message(d, p)]).status_code == 409
        assert push(c, h, [op(d, p), message(d, p)]).status_code == 200
        d2, h2 = enroll(store, c)
        assert push(c, h2, [message(d2, p, revision=3)]).status_code == 409
        assert push(c, h, [message(d, p, 'conflicting revision')]).status_code == 409
        assert push(c, h, [message(d, p, revision=3)]).status_code == 200
        assert push(c, h, [message(d, p, 'stale revision', 2)]).status_code == 200
        invalid = message(d, p, revision=4)
        invalid['payload']['order'] = 'invalid'
        assert push(c, h, [invalid]).status_code == 400
        p2 = project(c, h, 'other')
        assert push(c, h, [message(d, p2)]).status_code == 409


def upload(c, h, operation):
    import hashlib
    raw = json.dumps(operation, ensure_ascii=False, sort_keys=True).encode()
    r = c.post('/v1/uploads', headers=h, json={
        'global_project_id': operation['global_project_id'], 'entity_id': operation['entity_id'],
        'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
    assert r.status_code == 200, r.text
    uid = r.json()['upload_id']
    chunks = [raw[i:i+262144] for i in range(0, len(raw), 262144)]
    return uid, chunks, raw


def test_large_operation_chunks_integrity_expiry_delete_and_download(tmp_path):
    import hashlib
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        assert push(c, h, [op(d, p)]).status_code == 200
        large = message(d, p, '人工大输出' * 150000)
        uid, chunks, raw = upload(c, h, large)
        assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code == 409
        for i, chunk in enumerate(chunks):
            assert c.put(f'/v1/uploads/{uid}/chunks/{i}', headers=h, content=chunk).status_code == 200
        assert c.put(f'/v1/uploads/{uid}/chunks/0', headers=h, content=chunks[0]).status_code == 200
        assert c.put(f'/v1/uploads/{uid}/chunks/0', headers=h, content=b'x' * len(chunks[0])).status_code == 409
        _, outsider = enroll(store, c, 'b')
        assert c.post(f'/v1/uploads/{uid}/commit', headers=outsider).status_code == 403
        assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code == 200
        assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code == 200
        page = c.get('/v1/sync/pull', headers=h).json()
        descriptor = page['operations'][1]
        assert descriptor['sha256'] == hashlib.sha256(raw).hexdigest()
        downloaded = b''.join(c.get(f'/v1/operations/{large["op_id"]}/chunks/{i}', headers=h,
                                     params={'epoch': store.epoch}).content for i in range(len(chunks)))
        assert downloaded == raw
        deletion = op(d, p, 'message', 'message.delete', 2)
        deletion['payload'] = {}
        assert push(c, h, [deletion]).status_code == 200
        assert c.get(f'/v1/operations/{large["op_id"]}/chunks/0', headers=h,
                     params={'epoch': store.epoch}).status_code == 404
        assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code in (404, 410)
        assert store.db.execute('SELECT count(*) FROM chunks').fetchone()[0] == 0
        incomplete = message(d, p, 'never complete', 4)
        incomplete['entity_id'] = 'unfinished'
        uid2, _, _ = upload(c, h, incomplete)
        store.cleanup(now=10**12)
        assert c.post(f'/v1/uploads/{uid2}/commit', headers=h).status_code == 404


def test_backup_restore_changes_epoch_and_exclusive_access(tmp_path):
    from memory_hub.sync_server.store import ServerStore
    store, c = server(tmp_path)
    backup = tmp_path/'backup.db'
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        push(c, h, [op(d, p)])
        cursor = c.get('/v1/sync/pull', headers=h).json()['cursor']
        store.backup(backup)
        with pytest.raises(RuntimeError):
            ServerStore(store.path)
        with pytest.raises(RuntimeError):
            ServerStore.restore(store.path, backup)
    ServerStore.restore(store.path, backup)
    restored, c = server(tmp_path)
    with restored, c:
        assert c.get('/v1/sync/pull', headers=h, params={'cursor': cursor}).status_code == 409
        assert c.get('/v1/sync/status', headers=h).json()['uploads_paused'] is True
        assert push(c, h, [op(d, p, 'new')]).status_code == 409



def test_chunk_digest_mismatch_and_limits(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        push(c, h, [op(d, p)])
        uid, chunks, raw = upload(c, h, message(d, p))
        assert c.put(f'/v1/uploads/{uid}/chunks/0', headers=h, content=b'x'*len(raw)).status_code == 200
        assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code == 409
        assert len(c.get('/v1/sync/pull', headers=h).json()['operations']) == 1
        assert c.put(f'/v1/uploads/{uid}/chunks/1', headers=h, content=b'x').status_code == 400
        assert c.put(f'/v1/uploads/{uid}/chunks/0', headers=h, content=b'x'*262145).status_code == 413
        assert c.post('/v1/uploads', headers=h, json={'global_project_id':p, 'entity_id':'message',
                      'size':33*1024*1024, 'sha256':'0'*64}).status_code == 400


def test_repeated_deletion_keeps_tombstone_and_rejects_body(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        deletion = op(d,p,'message','message.delete')
        assert push(c,h,[deletion]).status_code == 400
        deletion['payload'] = {}
        assert push(c,h,[deletion]).status_code == 200
        assert push(c,h,[deletion]).status_code == 200
        newer = {**deletion, 'op_id':str(uuid4())}
        assert push(c,h,[newer]).status_code == 200
        assert c.get('/v1/sync/pull',headers=h).json()['operations'] == [newer]


def test_cli_pair_revoke_backup_restore(tmp_path):
    import subprocess
    import sys
    path = tmp_path/'cli.db'
    def run(*args):
        return subprocess.run([sys.executable, '-m', 'memory_hub.sync_server', '--database', str(path), *args],
                              capture_output=True, text=True, timeout=20)
    result = run('pair', '--account', 'artificial')
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['pairing_code']
    assert run('backup', str(tmp_path/'copy.db')).returncode == 0
    assert run('restore', str(tmp_path/'copy.db')).returncode == 0
    assert run('resume', '--deletions-reconciled').returncode == 0
    assert run('revoke', 'artificial-device').returncode == 0


def test_invalid_backup_does_not_destroy_live_database(tmp_path):
    import sqlite3
    from memory_hub.sync_server.store import ServerStore
    path = tmp_path/'cloud.db'
    with ServerStore(path) as s:
        epoch = s.epoch
    with sqlite3.connect(tmp_path/'invalid.db') as db:
        db.execute('CREATE TABLE unrelated(id)')
    with pytest.raises(ValueError):
        ServerStore.restore(path,tmp_path/'invalid.db')
    with ServerStore(path) as s:
        assert s.epoch == epoch


def test_tombstone_rejects_new_temporary_body_and_revocation_cleans_uploads(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        d,h = enroll(store,c)
        p = project(c,h)
        uid, chunks, raw = upload(c,h,message(d,p))
        assert c.put(f'/v1/uploads/{uid}/chunks/0',headers=h,content=raw).status_code == 200
        deletion = op(d,p,'message','message.delete')
        deletion['payload'] = {}
        assert push(c,h,[deletion]).status_code == 200
        assert c.post('/v1/uploads',headers=h,json={'global_project_id':p,'entity_id':'message',
                      'size':5,'sha256':'0'*64}).status_code == 410
        pending = message(d,p)
        pending['entity_id'] = 'other'
        uid,_,raw = upload(c,h,pending)
        c.put(f'/v1/uploads/{uid}/chunks/0',headers=h,content=raw)
        store.revoke(d)
        assert store.db.execute('SELECT count(*) FROM chunks').fetchone()[0] == 0


def test_local_session_can_span_projects_without_cross_project_message_access(tmp_path):
    from memory_hub.storage.store import HubStore
    from memory_hub.sync.identity import SyncIdentity
    from memory_hub.sync.store import SyncStore
    store,c = server(tmp_path)
    with store,c:
        hub = HubStore(tmp_path/'local'/'hub.db')
        try:
            sync = SyncStore(hub)
            code = store.create_pairing('a')
            result = c.post('/v1/devices/enroll',json={'code':code,'device_id':sync.identity.device_id})
            h = {'Authorization':'Bearer '+result.json()['token']}
            p1,p2 = project(c,h,'first'),project(c,h,'second')
            l1,l2 = hub.create_project('first',[]),hub.create_project('second',[])
            SyncIdentity(hub).bind_project(l1,p1)
            SyncIdentity(hub).bind_project(l2,p2)
            hub.add_message(l1,'same-native-session','codex','one','user','first',source='synthetic',position=1)
            hub.add_message(l2,'same-native-session','codex','two','user','second',source='synthetic',position=2)
            operations = [json.loads(o.encode()) for o in sync.pending(100)]
            sessions = [o for o in operations if o['kind']=='session.upsert']
            assert sessions[0]['entity_id'] == sessions[1]['entity_id']
            assert push(c,h,operations).status_code == 200
            _,restricted = enroll(store,c,projects=[p2])
            page = c.get('/v1/sync/pull',headers=restricted).json()
            assert len(page['operations']) == 2
            assert all(o['global_project_id']==p2 for o in page['operations'])
            other,oh = enroll(store,c)
            forged = {**sessions[1],'device_id':other,'op_id':str(uuid4())}
            assert push(c,oh,[forged]).status_code == 409
            changed = {**operations[1],'global_project_id':p2,'op_id':str(uuid4())}
            assert push(c,h,[changed]).status_code == 409
        finally:
            hub.close()

def test_completed_upload_releases_quota_and_preserves_retry(tmp_path, monkeypatch):
    import memory_hub.sync_server.store as module
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        assert push(c, h, [op(d, p)]).status_code == 200
        value = message(d, p)
        raw = json.dumps(value).encode()
        monkeypatch.setattr(module, 'MAX_UPLOAD', len(raw) + 100)
        for number in range(4):
            value['entity_id'] = f'message-{number}'
            value['op_id'] = str(uuid4())
            uid, chunks, raw = upload(c, h, value)
            for index, chunk in enumerate(chunks):
                assert c.put(f'/v1/uploads/{uid}/chunks/{index}', headers=h, content=chunk).status_code == 200
            assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code == 200
            assert c.post(f'/v1/uploads/{uid}/commit', headers=h).status_code == 200
            assert store.db.execute('SELECT count(*) FROM chunks').fetchone()[0] == 0


def test_restore_keeps_current_device_registry(tmp_path):
    from memory_hub.sync_server.store import ServerStore
    store, c = server(tmp_path)
    backup = tmp_path/'backup.db'
    with store, c:
        lost, lost_headers = enroll(store, c)
        store.backup(backup)
        _, later_headers = enroll(store, c)
        store.revoke(lost)
    ServerStore.restore(store.path, backup)
    restored, c = server(tmp_path)
    with restored, c:
        assert c.get('/v1/sync/status', headers=lost_headers).status_code == 401
        assert c.get('/v1/sync/status', headers=later_headers).status_code == 200


def test_identical_or_stale_revisions_are_acknowledged_without_new_download(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        d, h = enroll(store, c)
        p1, p2 = project(c, h), project(c, h, 'second')
        first = [op(d, p1), message(d, p1)]
        assert push(c, h, first).status_code == 200
        newer = message(d, p1, 'newer', revision=2)
        again = [op(d, p1), message(d, p1), op(d, p2), newer, message(d, p1)]
        assert push(c, h, again).json()['acknowledged'] == [o['op_id'] for o in again]
        pulled = c.get('/v1/sync/pull', headers=h).json()['operations']
        assert [o['op_id'] for o in pulled] == [first[0]['op_id'], first[1]['op_id'],
                                               again[2]['op_id'], newer['op_id']]


def test_restore_blocks_content_until_reconciliation(tmp_path):
    from memory_hub.sync_server.store import ServerStore
    store, c = server(tmp_path)
    backup = tmp_path/'backup.db'
    with store, c:
        d, h = enroll(store, c)
        p = project(c, h)
        assert push(c, h, [op(d, p), message(d, p)]).status_code == 200
        store.backup(backup)
    ServerStore.restore(store.path, backup)
    restored, c = server(tmp_path)
    with restored, c:
        assert c.get('/v1/sync/pull', headers=h).status_code == 409
        assert c.get('/v1/sync/status', headers=h).status_code == 200
        restored.resume()
        assert c.get('/v1/sync/pull', headers=h).status_code == 200


def test_pull_small_operations_uses_bounded_queries(tmp_path):
    store, c = server(tmp_path)
    with store, c:
        device, headers = enroll(store, c)
        pid = project(c, headers)
        operations = [op(device, pid, entity=f'session-{i}') for i in range(100)]
        assert push(c, headers, operations).status_code == 200
        authenticated = store.authenticate(headers['Authorization'][7:])
        queries = []
        store.db.set_trace_callback(queries.append)
        try:
            result = store.pull(authenticated)
        finally:
            store.db.set_trace_callback(None)
        assert result['operations'] == operations
        assert not result['has_more']
        assert sum(q.startswith('SELECT') for q in queries) <= 3
