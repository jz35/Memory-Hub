import pytest
from memory_hub.storage.store import HubStore
from memory_hub.sync.identity import SyncIdentity
from memory_hub.sync.store import SyncStore
from memory_hub.sync.protocol import SyncOperation


def setup_store(path):
    hub = HubStore(path)
    pid = hub.create_project('project', [])
    SyncIdentity(hub).bind_project(pid, 'global-project')
    return hub, pid, SyncStore(hub)


def write(hub, pid, text='hello', key='one'):
    return hub.add_message(pid, 'chat', 'codex', key, 'tool', text,
                           source='synthetic', position=1, evidence={'call_id': 'call-1'})


def test_write_queue_atomic_and_persistent(tmp_path, monkeypatch):
    hub, pid, sync = setup_store(tmp_path / 'hub.db')
    original = SyncStore.enqueue
    def fail(self, op):
        original(self, op)
        raise RuntimeError('injected')
    monkeypatch.setattr(SyncStore, 'enqueue', fail)
    with pytest.raises(RuntimeError):
        write(hub, pid)
    assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
    assert sync.pending(100) == []
    monkeypatch.setattr(SyncStore, 'enqueue', original)
    mid = write(hub, pid)
    ops = sync.pending(100)
    assert [op.kind for op in ops] == ['session.upsert', 'message.upsert']
    assert write(hub, pid) == mid
    assert sync.pending(100) == ops
    hub.close()
    hub = HubStore(tmp_path / 'hub.db')
    assert SyncStore(hub).pending(100) == ops
    SyncStore(hub).acknowledge([op.op_id for op in ops])
    assert SyncStore(hub).pending(100) == []
    hub.close()


def test_import_idempotent_revision_readonly_and_tools(tmp_path):
    a, pa, sa = setup_store(tmp_path / 'a' / 'hub.db')
    b, pb, sb = setup_store(tmp_path / 'b' / 'hub.db')
    mid = write(a, pa)
    old = sa.pending(100)
    sb.apply_batch(old, '1')
    sb.apply_batch(old, '1')
    assert sb.pending(100) == []
    assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
    write(a, pa, 'new output')
    sb.apply_batch(sa.pending(100), '2')
    sb.apply_batch(old, '3')
    assert b.db.execute('SELECT text FROM messages').fetchone()[0] == 'new output'
    row = b.db.execute('SELECT * FROM messages').fetchone()
    session = b.db.execute('SELECT * FROM sessions').fetchone()
    with pytest.raises(ValueError, match='read.only'):
        b.add_message(pb, session['source_session_id'], session['tool'], row['native_key'],
                      'tool', 'changed', source='x', position=0)
    write(a, pa, 'result', key='two')
    sb.apply_batch(sa.pending(100), '4')
    rows = b.db.execute('SELECT session_id,evidence FROM messages').fetchall()
    assert len(rows) == 2 and rows[0]['session_id'] == rows[1]['session_id']
    assert all('call-1' in row['evidence'] for row in rows)
    a.delete_messages(pa, [mid])
    deletion = sa.pending(100)[-1]
    sb.apply_batch([deletion], '5')
    sb.apply_batch(old, '6')
    assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
    assert sb.pending(100) == []
    a.close()
    b.close()


def test_batch_failure_rolls_back_messages_and_cursor(tmp_path):
    a, pa, sa = setup_store(tmp_path / 'a' / 'hub.db')
    b, pb, sb = setup_store(tmp_path / 'b' / 'hub.db')
    write(a, pa)
    ops = sa.pending(100)
    bad = SyncOperation(1, 'bad', 'remote', 'global-project', 'missing', 'message.upsert', 1,
                        {**ops[-1].payload, 'session_id': 'missing-session'})
    with pytest.raises(ValueError):
        sb.apply_batch(ops + [bad], 'lost')
    assert sb.cursor() is None
    assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
    sb.apply_batch(ops, 'ok')
    assert sb.cursor() == 'ok'
    a.close()
    b.close()


def test_global_delete_from_receiver_blocks_new_revision(tmp_path):
    a, pa, sa = setup_store(tmp_path / 'a' / 'hub.db')
    b, pb, sb = setup_store(tmp_path / 'b' / 'hub.db')
    write(a, pa)
    sb.apply_batch(sa.pending(100), '1')
    remote_mid = b.db.execute('SELECT id FROM messages').fetchone()[0]
    b.delete_messages(pb, [remote_mid])
    write(a, pa, 'offline revision')
    sb.apply_batch(sa.pending(100), '2')
    assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
    sa.apply_batch(sb.pending(100), '3')
    assert write(a, pa, 'resurrect') is None
    assert a.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
    a.close()
    b.close()

def test_operation_conflict_and_wrong_owner_roll_back(tmp_path):
    from dataclasses import replace
    a, pa, sa = setup_store(tmp_path / 'a' / 'hub.db')
    b, pb, sb = setup_store(tmp_path / 'b' / 'hub.db')
    write(a, pa)
    ops = sa.pending(100)
    sb.apply_batch(ops, '1')
    with pytest.raises(ValueError, match='conflict'):
        sb.apply_batch([replace(ops[-1], payload={**ops[-1].payload, 'text': 'forged'})], '2')
    with pytest.raises(ValueError, match='owner'):
        sb.apply_batch([replace(ops[-1], op_id='other', device_id='other', revision=99)], '2')
    assert sb.cursor() == '1'
    assert b.db.execute('SELECT text FROM messages').fetchone()[0] == 'hello'
    a.close()
    b.close()


def test_legacy_exclusions_stay_deleted_when_bound(tmp_path):
    hub = HubStore(tmp_path / 'hub.db')
    pid = hub.create_project('old', [])
    mid = write(hub, pid)
    hub.delete_messages(pid, [mid])
    SyncIdentity(hub).bind_project(pid, 'global-project')
    assert write(hub, pid) is None
    assert SyncStore(hub).pending(100) == []
    hub.close()


def test_unbound_project_has_no_upload_and_delete_queue_is_atomic(tmp_path, monkeypatch):
    hub = HubStore(tmp_path / 'hub.db')
    pid = hub.create_project('local', [])
    mid = write(hub, pid)
    sync = SyncStore(hub)
    assert sync.pending(100) == []
    SyncIdentity(hub).bind_project(pid, 'global-project')
    write(hub, pid, 'revision')
    before = sync.pending(100)
    original = SyncStore.enqueue
    def fail(self, op):
        original(self, op)
        raise RuntimeError('injected delete failure')
    monkeypatch.setattr(SyncStore, 'enqueue', fail)
    with pytest.raises(RuntimeError):
        hub.delete_messages(pid, [mid])
    assert sync.pending(100) == before
    assert hub.db.execute('SELECT text FROM messages').fetchone()[0] == 'revision'
    assert hub.db.execute('SELECT count(*) FROM sync_tombstones').fetchone()[0] == 0
    hub.close()

def test_local_cannot_append_to_imported_session(tmp_path):
    a, pa, sa = setup_store(tmp_path / 'a' / 'hub.db')
    b, pb, sb = setup_store(tmp_path / 'b' / 'hub.db')
    write(a, pa)
    sb.apply_batch(sa.pending(100), '1')
    session = b.db.execute('SELECT * FROM sessions').fetchone()
    with pytest.raises(ValueError, match='read.only'):
        b.add_message(pb, session['source_session_id'], session['tool'], 'new-native-key',
                      'tool', 'forged', source='x', position=0)
    a.close()
    b.close()

def test_legacy_exclusion_conversion_and_source_order(tmp_path):
    hub = HubStore(tmp_path / 'hub.db')
    pid = hub.create_project('old', [])
    deleted = write(hub, pid)
    hub.delete_messages(pid, [deleted])
    write(hub, pid, key='remaining')
    SyncIdentity(hub).bind_project(pid, 'global-project')
    sync = SyncStore(hub)
    assert sync.migrate_exclusions(pid) == 1
    assert sync.migrate_exclusions(pid) == 0
    assert sync.pending(100)[0].kind == 'message.delete'
    assert hub.db.execute('SELECT count(*) FROM sync_tombstones').fetchone()[0] == 1
    other, po, so = setup_store(tmp_path / 'other' / 'hub.db')
    write(hub, pid, 'updated', key='remaining')
    ops = sync.pending(100)
    so.apply_batch(ops, '1')
    order = other.db.execute('SELECT source_order FROM sync_message_metadata').fetchone()[0]
    assert order == ops[-1].payload['order']
    hub.close()
    other.close()

def test_own_device_newer_revision_keeps_original_id(tmp_path):
    from dataclasses import replace
    hub, pid, sync = setup_store(tmp_path / 'hub.db')
    mid = write(hub, pid)
    op = sync.pending(100)[-1]
    sync.apply_batch([replace(op, op_id='recovered-newer', revision=2,
                             payload={**op.payload, 'text': 'recovered'})], '1')
    rows = hub.db.execute('SELECT id,text FROM messages').fetchall()
    assert [(r['id'], r['text']) for r in rows] == [(mid, 'recovered')]
    hub.close()


def test_tombstone_work_is_bounded_with_offline_backlog(tmp_path):
    hub, pid, sync = setup_store(tmp_path / 'hub.db')
    try:
        with hub.transaction():
            for i in range(5000):
                sync.emit('global-project', f'message-{i}', 'message.delete', 1, {})
        # An indexed deletion needs far fewer than 1,000 VM instructions even
        # with a large queue. Interrupt full scans to catch an offline regression.
        hub.db.set_progress_handler(lambda: 1, 1000)
        try:
            with hub.transaction():
                sync._tombstone('message-2500', 'global-project')
        finally:
            hub.db.set_progress_handler(None, 0)
        assert hub.db.execute('SELECT count(*) FROM sync_outbox').fetchone()[0] == 4999
        assert not hub.db.execute(
            "SELECT 1 FROM sync_outbox WHERE json_extract(body,'$.entity_id')='message-2500'"
        ).fetchone()
    finally:
        hub.close()


def test_cached_sync_identity_recovers_after_initial_transaction_rollback(tmp_path):
    from contextlib import closing

    with closing(HubStore(tmp_path / 'hub.db')) as hub:
        project = hub.create_project('P', [])
        cached = None
        with pytest.raises(RuntimeError, match='rollback'):
            with hub.transaction():
                cached = hub.sync_store
                cached.identity.bind_project(project, 'global')
                write(hub, project)
                raise RuntimeError('rollback')
        assert hub.db.execute('SELECT count(*) FROM sync_devices').fetchone()[0] == 0
        assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
        assert cached.pending(100) == []
        # Reuse the same cached object, including its previously rolled-back
        # registration. New local FK mappings must still be valid.
        cached.identity.bind_project(project, 'global')
        assert hub.sync_store is cached
        mid = write(hub, project)
        queued = cached.pending(100)
        assert [op.kind for op in queued] == ['session.upsert', 'message.upsert']
        assert hub.db.execute('SELECT device_id FROM sync_devices').fetchone()[0] == hub.local_device_id
        assert hub.db.execute('PRAGMA foreign_key_check').fetchall() == []
        cached.acknowledge([op.op_id for op in queued])
        with closing(HubStore(tmp_path / 'receiver' / 'hub.db')) as receiver:
            target = receiver.create_project('P', [])
            incoming = receiver.sync_store
            incoming.identity.bind_project(target, 'global')
            incoming.apply_batch(queued, '1')
            assert receiver.db.execute('SELECT text FROM messages').fetchone()[0] == 'hello'
            row = receiver.db.execute('SELECT * FROM messages').fetchone()
            session = receiver.db.execute('SELECT * FROM sessions').fetchone()
            with pytest.raises(ValueError, match='read.only'):
                receiver.add_message(target, session['source_session_id'], session['tool'], row['native_key'],
                                     'user', 'attempted edit', source='synthetic', position=0)
            assert incoming.pending(100) == []
        device = hub.local_device_id
        assert mid
    with closing(HubStore(tmp_path / 'hub.db')) as reopened:
        assert reopened.local_device_id == device
        assert reopened.sync_store.identity.device_id == device


def test_claude_messages_stay_local_when_project_is_synced(tmp_path):
    from contextlib import closing
    from uuid import uuid4

    with closing(HubStore(tmp_path / 'local.sqlite3')) as store:
        project = store.create_project('Local Claude conversations', [])
        sync = store.sync_store
        sync.identity.bind_project(project, str(uuid4()))
        first = store.add_message(project, 'session', 'claude', 'first', 'user', 'local first',
                                  source='fixture', position=0)
        store.add_message(project, 'session', 'claude', 'second', 'assistant', 'local second',
                          source='fixture', position=1)
        store.archives.set(project, True, session_id='claude:session')
        store.delete_messages(project, [first])
        sync.migrate_exclusions(project)
        sync.publish_archives(project)
        assert sync.pending(10) == []
