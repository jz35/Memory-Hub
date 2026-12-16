import sqlite3

import pytest

from memory_hub.storage.migrations import SCHEMA_VERSION
from memory_hub.storage.store import HubStore


def legacy(path):
    store = HubStore(path)
    pid = store.create_project('old', [])
    store.add_message(pid, 'chat', 'codex', '1', 'user', 'old evidence', source='synthetic', position=0)
    ident = store.db.execute('SELECT id FROM messages').fetchone()[0]
    for table in ('message_chunks', 'device_names', 'sync_parked', 'sync_client_state', 'sync_project_state', 'sync_upload_state', 'sync_download_state', 'sync_download_chunks', 'sync_message_metadata', 'sync_outbox', 'sync_applied_ops', 'sync_cursor', 'sync_tombstones', 'sync_messages', 'sync_sessions', 'sync_projects', 'sync_roots', 'sync_devices'):
        store.db.execute(f'DROP TABLE {table}')
    store.db.execute('PRAGMA user_version=2')
    store.close()
    return ident


def test_upgrade_preserves_ids_and_creates_once_only_backup(tmp_path):
    path = tmp_path / 'hub.sqlite3'
    ident = legacy(path)
    store = HubStore(path)
    assert store.db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    assert store.db.execute('SELECT id FROM messages').fetchone()[0] == ident
    assert store.search_context(store.list_projects()[0]['id'], 'evidence')['items']
    store.close()
    backups = list(tmp_path.glob('pre-v03-*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 2
    HubStore(path).close()
    assert list(tmp_path.glob('pre-v03-*.sqlite3')) == backups


def test_v05_upgrade_defaults_existing_projects_and_conversations_to_active(tmp_path, monkeypatch):
    import memory_hub.storage.migrations as migrations
    from memory_hub.retrieval.web_queries import conversations, project_state

    path = tmp_path / 'v05.db'
    with monkeypatch.context() as legacy_schema:
        legacy_schema.setattr(migrations, 'SCHEMA_VERSION', 10)
        legacy_store = HubStore(path)
        project = legacy_store.create_project('v0.5.0 project', [])
        message = legacy_store.add_message(project, 'chat', 'codex', '1', 'user', 'existing conversation',
                                           source='fixture', position=0)
        legacy_store.db.execute("INSERT INTO diagnostics VALUES('legacy-source','error','legacy failure','earlier')")
        legacy_store.close()
    upgraded = HubStore(path)
    try:
        assert upgraded.db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
        assert project_state(upgraded, tmp_path / 'cursor')[0]['archived'] is False
        assert conversations(upgraded, {'project_id': project})['items'][0]['archived'] is False
        assert upgraded.read_conversation(project, 'codex:chat')['items'][0]['id'] == message
        legacy_diagnostic, = upgraded.status()['sources']
        assert legacy_diagnostic['source_id'] == 'legacy-source'
        assert legacy_diagnostic['detail'] == 'legacy failure'
        assert not legacy_diagnostic.get('project_ids')
        backup, = tmp_path.glob('pre-v11-*.sqlite3')
        with sqlite3.connect(backup) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 10
    finally:
        upgraded.close()


def test_failed_migration_rolls_back_schema_and_version(tmp_path, monkeypatch):
    import memory_hub.storage.migrations as migrations
    path = tmp_path / 'hub.sqlite3'
    ident = legacy(path)
    def broken(db):
        db.execute('CREATE TABLE half_migrated(x)')
        raise RuntimeError('injected migration failure')
    monkeypatch.setitem(migrations.MIGRATIONS, 3, broken)
    with pytest.raises(RuntimeError, match='injected'):
        HubStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 2
        assert db.execute("SELECT name FROM sqlite_master WHERE name='half_migrated'").fetchone() is None
        assert db.execute('SELECT id FROM messages').fetchone()[0] == ident


def test_version_8_without_v7_tables_is_not_downgraded(tmp_path):
    path = tmp_path / 'odd.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version=8')
    with pytest.raises(ValueError, match='newer'):
        HubStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 8


def test_future_schema_is_not_downgraded(tmp_path):
    path = tmp_path / 'future.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA user_version=99')
    with pytest.raises(ValueError, match='newer'):
        HubStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 99


def test_concurrent_open_performs_only_one_upgrade(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / 'shared.sqlite3'
    ident = legacy(path)
    def open_database(_):
        store = HubStore(path)
        try:
            return store.db.execute('SELECT id FROM messages').fetchone()[0]
        finally:
            store.close()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(open_database, range(4))) == [ident] * 4
    assert len(list(tmp_path.glob('pre-v03-*.sqlite3'))) == 1


def test_v4_client_migration_backup_and_rollback(tmp_path, monkeypatch):
    import memory_hub.storage.migrations as migrations
    path = tmp_path / 'v4.db'
    hub = HubStore(path)
    pid = hub.create_project('synthetic', [])
    mid = hub.add_message(pid, 'test', 'codex', 'one', 'user', 'synthetic', source='test', position=0)
    for table in ('message_chunks', 'device_names', 'sync_parked', 'sync_client_state', 'sync_project_state', 'sync_upload_state', 'sync_download_state', 'sync_download_chunks'):
        hub.db.execute(f'DROP TABLE {table}')
    for index in ('sync_outbox_entity', 'sync_outbox_project'):
        hub.db.execute(f'DROP INDEX {index}')
    hub.db.execute('PRAGMA user_version=4')
    hub.close()
    original = migrations.MIGRATIONS[5]

    def fail(db):
        original(db)
        raise RuntimeError('injected v5 failure')

    monkeypatch.setitem(migrations.MIGRATIONS, 5, fail)
    with pytest.raises(RuntimeError):
        HubStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 4
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_client_state'").fetchone() is None
    monkeypatch.setitem(migrations.MIGRATIONS, 5, original)
    hub = HubStore(path)
    assert hub.db.execute('SELECT id FROM messages').fetchone()[0] == mid
    assert hub.db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
    assert hub.db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_parked'").fetchone()
    hub.close()
    assert list(tmp_path.glob('pre-v05-*.sqlite3'))
