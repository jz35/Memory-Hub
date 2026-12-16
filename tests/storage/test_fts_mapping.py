"""FTS row mapping, upgrade fidelity and transactional write-path acceptance."""
from contextlib import closing
import json
import sqlite3

import pytest

import memory_hub.storage.migrations as migrations
from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore
from memory_hub.sync.identity import SyncIdentity
from memory_hub.sync.protocol import SyncOperation
from memory_hub.sync.store import SyncStore


def add(hub, project, key, text, **kwargs):
    return hub.add_message(project, 'mapping', 'codex', key, 'user', text,
                           source='synthetic', position=0,
                           timestamp='2026-10-01T00:00:00Z', **kwargs)


def fts_rows(db):
    return [tuple(row) for row in db.execute('SELECT rowid,message_id,chunk,body FROM message_fts ORDER BY rowid')]


def assert_mapping(db):
    actual = [tuple(row) for row in db.execute(
        'SELECT fts_rowid,message_id,chunk FROM message_chunks ORDER BY fts_rowid')]
    expected = [row[:3] for row in fts_rows(db)]
    assert actual == expected
    assert not db.execute('SELECT 1 FROM message_chunks c LEFT JOIN messages m '
                          'ON m.id=c.message_id WHERE m.id IS NULL').fetchone()


def search_pages(hub, project, query):
    result, cursor = [], None
    while True:
        page = hub.search_context(project, query, limit=1, max_chars=256, cursor=cursor)
        result.append(page)
        cursor = page['next_cursor']
        if cursor is None:
            return result


def legacy(path, version):
    with closing(HubStore(path)) as hub:
        project = hub.create_project('synthetic', [])
        add(hub, project, 'normal', 'alpha 验证码 auth_timeout', evidence={'call_id': 'fixture'})
        add(hub, project, 'long', '背景材料。'*800+' alpha TAILQ928')
        add(hub, project, 'empty', '')
        before = {query: search_pages(hub, project, query) for query in ('alpha', '验证码', 'TAILQ928')}
        rows = fts_rows(hub.db)
        hub.db.execute('DROP TABLE IF EXISTS message_chunks')
        # Non-contiguous rowids catch migrations that reconstruct FTS instead of copying the mapping.
        hub.db.execute('DELETE FROM message_fts')
        hub.db.executemany('INSERT INTO message_fts(rowid,message_id,chunk,body) VALUES(?,?,?,?)',
                           [(31+i*7, *row[1:]) for i, row in enumerate(rows)])
        if version == 6:
            hub.db.execute('DROP TABLE IF EXISTS device_names')
        else:
            hub.db.execute('CREATE TABLE IF NOT EXISTS device_names('
                           'device_id TEXT PRIMARY KEY,name TEXT NOT NULL,pending INTEGER NOT NULL DEFAULT 0)')
            hub.db.execute("INSERT INTO device_names VALUES('synthetic-device','Synthetic PC',1)")
        hub.db.execute(f'PRAGMA user_version={version}')
        return project, fts_rows(hub.db), before


@pytest.mark.parametrize('version', [6, 7])
def test_upgrade_preserves_fts_rowids_search_pages_evidence_and_device_names(tmp_path, monkeypatch, version):
    path = tmp_path/'hub.db'
    project, original, before = legacy(path, version)
    import memory_hub.storage.messages as message_module

    def no_retokenization(_):
        raise AssertionError('migration must not regenerate tokens')

    with monkeypatch.context() as patch:
        patch.setattr(message_module, 'tokens', no_retokenization)
        hub = HubStore(path)
    with closing(hub):
        assert hub.db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        assert fts_rows(hub.db) == original
        assert_mapping(hub.db)
        assert {query: search_pages(hub, project, query) for query in before} == before
        if version == 7:
            assert tuple(hub.db.execute('SELECT * FROM device_names').fetchone()) == (
                'synthetic-device', 'Synthetic PC', 1)
    backups = list(tmp_path.glob(f'pre-v{version+1:02d}-*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as old:
        assert old.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert old.execute('PRAGMA user_version').fetchone()[0] == version
        assert fts_rows(old) == original
    with closing(HubStore(path)) as reopened:
        assert_mapping(reopened.db)
    assert list(tmp_path.glob(f'pre-v{version+1:02d}-*.sqlite3')) == backups


@pytest.mark.parametrize('version', [6, 7])
def test_upgrade_failure_rolls_back_mapping_fts_version_and_prior_migrations(tmp_path, monkeypatch, version):
    path = tmp_path/'hub.db'
    _, original, _ = legacy(path, version)
    original_migration = migrations.MIGRATIONS.get(7)

    def broken(db):
        if original_migration:
            original_migration(db)
        else:
            db.execute('CREATE TABLE message_chunks(fts_rowid INTEGER PRIMARY KEY,message_id TEXT,chunk INTEGER)')
        db.execute('DELETE FROM message_fts WHERE rowid=?', (original[0][0],))
        raise RuntimeError('injected v7 interruption')

    monkeypatch.setitem(migrations.MIGRATIONS, 7, broken)
    with pytest.raises(RuntimeError, match='injected v7'):
        HubStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == version
        assert fts_rows(db) == original
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='message_chunks'").fetchone() is None
        assert bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='device_names'").fetchone()) == (version == 7)
    backups = list(tmp_path.glob(f'pre-v{version+1:02d}-*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert fts_rows(backup) == original
        assert backup.execute('PRAGMA user_version').fetchone()[0] == version


def test_insert_revision_and_delete_keep_all_chunks_consistent(tmp_path):
    with closing(HubStore(tmp_path/'hub.db')) as hub:
        project = hub.create_project('synthetic', [])
        normal = add(hub, project, 'normal', 'alpha')
        long = add(hub, project, 'long', 'oldmarker '*400)
        empty = add(hub, project, 'empty', '')
        assert_mapping(hub.db)
        assert hub.db.execute('SELECT count(*) FROM message_chunks WHERE message_id=?', (empty,)).fetchone()[0] == 1
        assert hub.db.execute('SELECT count(*) FROM message_chunks WHERE message_id=?', (long,)).fetchone()[0] > 1
        normal_rows = [row for row in fts_rows(hub.db) if row[1] == normal]
        add(hub, project, 'long', 'newmarker')
        assert_mapping(hub.db)
        assert not hub.search_context(project, 'oldmarker')['items']
        assert hub.search_context(project, 'newmarker')['items'][0]['id'] == long
        hub.delete_messages(project, [long, empty])
        assert_mapping(hub.db)
        assert fts_rows(hub.db) == normal_rows
        assert add(hub, project, 'long', 'resurrect') is None


@pytest.mark.parametrize('operation', ['insert', 'revision', 'delete'])
def test_partial_mapping_failure_rolls_back_body_fts_exclusions_and_queue(tmp_path, operation):
    with closing(HubStore(tmp_path/'hub.db')) as hub:
        project = hub.create_project('synthetic', [])
        SyncIdentity(hub).bind_project(project, 'synthetic-project')
        original = add(hub, project, 'existing', 'originalmarker '*300)
        before = fts_rows(hub.db)
        pending = hub.sync_store.pending(100)
        if operation == 'delete':
            hub.db.execute("CREATE TEMP TRIGGER fail_mapping BEFORE DELETE ON message_chunks "
                           "BEGIN SELECT RAISE(ABORT,'injected mapping failure'); END")
        else:
            hub.db.execute("CREATE TEMP TRIGGER fail_mapping BEFORE INSERT ON message_chunks WHEN NEW.chunk=1 "
                           "BEGIN SELECT RAISE(ABORT,'injected mapping failure'); END")
        with pytest.raises(sqlite3.IntegrityError, match='injected mapping'):
            if operation == 'delete':
                hub.delete_messages(project, [original])
            else:
                add(hub, project, 'new' if operation == 'insert' else 'existing', 'changedmarker '*300)
        assert fts_rows(hub.db) == before
        assert_mapping(hub.db)
        assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
        assert hub.db.execute('SELECT count(*) FROM revisions').fetchone()[0] == 0
        assert hub.db.execute('SELECT count(*) FROM exclusions').fetchone()[0] == 0
        assert hub.sync_store.pending(100) == pending
        assert not hub.search_context(project, 'changedmarker')['items']


def test_delete_uses_mapping_index_and_fts_rowid_constraint(tmp_path):
    with closing(HubStore(tmp_path/'hub.db')) as hub:
        project = hub.create_project('synthetic', [])
        target = add(hub, project, 'target', 'unique_target '*200)
        with hub.transaction():
            for i in range(4000):
                add(hub, project, str(i), 'other_message')
        trace = []
        hub.db.set_trace_callback(trace.append)
        try:
            hub.delete_messages(project, [target])
        finally:
            hub.db.set_trace_callback(None)
        deletion = next(sql for sql in trace if sql.startswith('DELETE FROM message_fts'))
        plan = [row[3] for row in hub.db.execute('EXPLAIN QUERY PLAN '+deletion)]
        assert any('message_chunks_message' in step and 'SEARCH' in step for step in plan)
        assert any('VIRTUAL TABLE INDEX' in step and ':=' in step for step in plan), plan
        assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 4000
        assert_mapping(hub.db)


def test_sync_import_revision_delete_late_history_and_batch_rollback_keep_mapping(tmp_path):
    with closing(HubStore(tmp_path/'a'/'hub.db')) as a, closing(HubStore(tmp_path/'b'/'hub.db')) as b:
        pa, pb = a.create_project('A', []), b.create_project('B', [])
        SyncIdentity(a).bind_project(pa, 'synthetic-project')
        SyncIdentity(b).bind_project(pb, 'synthetic-project')
        sa, sb = SyncStore(a), SyncStore(b)
        mid = add(a, pa, 'long', 'oldmarker '*300, evidence={'call_id': 'synthetic'})
        old = sa.pending(100)
        bad = SyncOperation(1, 'bad', 'unknown', 'synthetic-project', 'missing', 'message.upsert', 1,
                            {**old[-1].payload, 'session_id': 'missing-session'})
        with pytest.raises(ValueError):
            sb.apply_batch(old+[bad], 'failed')
        assert sb.cursor() is None
        assert_mapping(b.db)
        assert not fts_rows(b.db)
        sb.apply_batch(old, 'first')
        assert_mapping(b.db)
        add(a, pa, 'long', 'newmarker '*400, evidence={'call_id': 'synthetic'})
        sb.apply_batch(sa.pending(100), 'revision')
        sb.apply_batch(old, 'late')
        assert_mapping(b.db)
        assert not b.search_context(pb, 'oldmarker')['items']
        assert b.search_context(pb, 'newmarker')['items'][0]['evidence']['call_id'] == 'synthetic'
        a.delete_messages(pa, [mid])
        sb.apply_batch(sa.pending(100), 'deleted')
        sb.apply_batch(old, 'late-after-delete')
        assert_mapping(a.db)
        assert_mapping(b.db)
        assert not fts_rows(a.db) and not fts_rows(b.db)


def test_collector_checkpoint_failure_rolls_back_mapping_and_retry_indexes_once(tmp_path, monkeypatch):
    source = tmp_path/'synthetic.jsonl'
    source.write_text(json.dumps({'type': 'response_item', 'payload': {
        'id': 'synthetic', 'type': 'message', 'role': 'user',
        'content': [{'type': 'input_text', 'text': 'collector_marker '*300}]}})+'\n', encoding='utf-8')
    with closing(HubStore(tmp_path/'hub.db')) as hub:
        project = hub.create_project('synthetic', [])
        collector = Collector(hub, [Source('codex', str(source), project)])
        original = hub.save_checkpoint

        def fail(*args):
            raise OSError('injected checkpoint failure')

        monkeypatch.setattr(hub, 'save_checkpoint', fail)
        collector.scan_once()
        assert_mapping(hub.db)
        assert not fts_rows(hub.db)
        monkeypatch.setattr(hub, 'save_checkpoint', original)
        collector.scan_once()
        collector.scan_once()
        assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
        assert_mapping(hub.db)
        assert hub.search_context(project, 'collector_marker')['items']


def test_concurrent_v6_upgrade_creates_one_backup_and_complete_mapping(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path/'hub.db'
    _, original, _ = legacy(path, 6)

    def open_and_check(_):
        with closing(HubStore(path)) as hub:
            assert_mapping(hub.db)
            return fts_rows(hub.db)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(open_and_check, range(4))) == [original]*4
    assert len(list(tmp_path.glob('pre-v07-*.sqlite3'))) == 1


def test_split_v8_stamp_upgrades_without_rewriting_rows(tmp_path):
    path = tmp_path/'hub.db'
    with closing(HubStore(path)) as hub:
        project = hub.create_project('synthetic', [])
        add(hub, project, 'one', 'originalmarker')
        original = fts_rows(hub.db)
        hub.db.execute('PRAGMA user_version=8')
    with closing(HubStore(path)) as hub:
        assert hub.db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        assert fts_rows(hub.db) == original
        assert_mapping(hub.db)
        assert hub.db.execute("SELECT name FROM sqlite_master WHERE name='handoffs'").fetchone()
    backups = list(tmp_path.glob('pre-v09-*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as old:
        assert old.execute('PRAGMA user_version').fetchone()[0] == 8
        assert fts_rows(old) == original


@pytest.mark.parametrize('interrupted', [False, True])
def test_upgrade_closes_backup_connections_on_success_and_failure(tmp_path, monkeypatch, interrupted):
    path = tmp_path/'hub.db'
    legacy(path, 6)
    connections = []
    real_connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs, factory=TrackedConnection)
        connections.append(connection)
        return connection

    migration = migrations.MIGRATIONS[7]

    def fail(db):
        migration(db)
        raise RuntimeError('injected upgrade interruption')

    hub = None
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, 'connect', connect)
            if interrupted:
                patch.setitem(migrations.MIGRATIONS, 7, fail)
                with pytest.raises(RuntimeError, match='injected upgrade'):
                    HubStore(path)
            else:
                hub = HubStore(path)
        assert len(connections) == 3
        assert all(connection.closed for connection in connections[1:])
        assert connections[0].closed == interrupted
    finally:
        if hub:
            hub.close()
        for connection in connections:
            connection.close()
    backup = next(tmp_path.glob('pre-v07-*.sqlite3'))
    standalone = tmp_path/'standalone.sqlite3'
    standalone.write_bytes(backup.read_bytes())
    with closing(sqlite3.connect(standalone.resolve().as_uri()+'?immutable=1', uri=True)) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
