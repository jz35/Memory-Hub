from concurrent.futures import ThreadPoolExecutor
import shutil
import sys

import pytest

from memory_hub.storage.store import HubStore


def test_projects_normalize_unicode_and_separators_but_reject_case_conflicts(tmp_path):
    from memory_hub.sync.identity import ProjectRegistry
    registry = ProjectRegistry(tmp_path / 'cloud.sqlite3')
    ident = registry.resolve_global_project('personal', 'café/app')
    assert registry.resolve_global_project('personal', 'cafe\u0301\\app') == ident
    assert registry.resolve_global_project('work', 'café/app') != ident
    with pytest.raises(ValueError, match='case'):
        registry.resolve_global_project('personal', 'CAFÉ/app')
    for path in ('/absolute', '../escape', 'a/../b', 'C:/project', ''):
        with pytest.raises(ValueError):
            registry.resolve_global_project('personal', path)


def test_concurrent_first_registration_gets_one_identity(tmp_path):
    from memory_hub.sync.identity import ProjectRegistry
    path = tmp_path / 'cloud.sqlite3'
    ProjectRegistry(path)
    def register(_):
        return ProjectRegistry(path).resolve_global_project('personal', 'memory-hub')
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert len(set(pool.map(register, range(12)))) == 1


def test_two_devices_map_paths_and_bind_explicitly(tmp_path):
    from memory_hub.sync.identity import ProjectRegistry, SyncIdentity
    cloud = ProjectRegistry(tmp_path / 'cloud.sqlite3')
    ids = []
    for name, root, directory in [('win', 'E:/Example', 'E:/Example/memory-hub'),
                                   ('mac', '/Users/example/Example', '/Users/example/Example/memory-hub')]:
        store = HubStore(tmp_path / name / 'hub.sqlite3')
        local = store.create_project('same name', [directory])
        identity = SyncIdentity(store)
        identity.bind_root('personal', root)
        global_id = identity.resolve_path(directory, cloud)
        assert identity.global_project(local) is None  # resolution never silently binds
        identity.bind_project(local, global_id)
        assert identity.global_project(local) == global_id
        ids.append(global_id)
        identity.bind_project(local, global_id)
        with pytest.raises(ValueError, match='bound'):
            identity.bind_project(local, cloud.resolve_global_project('other', 'memory-hub'))
        identity.bind_root('nested', root + '/memory-hub')
        with pytest.raises(ValueError, match='ambiguous'):
            identity.resolve_path(directory + '/child', cloud)
        store.close()
    assert ids[0] == ids[1]


def test_device_identity_survives_restart_but_not_database_copy(tmp_path):
    from memory_hub.sync.identity import SyncIdentity
    first = HubStore(tmp_path / 'a/hub.sqlite3')
    identity = SyncIdentity(first)
    device = identity.device_id
    pid = first.create_project('p', [])
    first.add_message(pid, 's', 'codex', '1', 'user', 'synthetic', source='synthetic', position=0)
    mid, sid = first.db.execute('SELECT id,session_id FROM messages').fetchone()
    message = identity.message_id(mid)
    session = identity.session_id(sid)
    assert identity.message_id(mid) == message
    first.backup(tmp_path / 'snapshot.sqlite3')
    first.close()
    reopened = HubStore(tmp_path / 'a/hub.sqlite3')
    assert SyncIdentity(reopened).device_id == device
    reopened.close()
    (tmp_path / 'b').mkdir()
    shutil.copyfile(tmp_path / 'snapshot.sqlite3', tmp_path / 'b/hub.sqlite3')
    copied = HubStore(tmp_path / 'b/hub.sqlite3')
    other = SyncIdentity(copied)
    assert other.device_id != device
    assert other.message_id(mid) == message and other.session_id(sid) == session
    copied.close()


def test_new_install_creates_private_device_identity(tmp_path):
    from memory_hub.config import HubConfig
    from memory_hub.sync.identity import get_device_id
    root = tmp_path / 'install'
    config = HubConfig.initialize(root)
    assert (root / 'device.json').exists()
    assert config.device_id == get_device_id(root)
    assert HubConfig.load(root).device_id == config.device_id


def test_one_local_root_cannot_silently_bind_multiple_logical_roots(tmp_path):
    from memory_hub.sync.identity import SyncIdentity
    store = HubStore(tmp_path / 'hub.sqlite3')
    identity = SyncIdentity(store)
    identity.bind_root('a', '/Projects')
    with pytest.raises(ValueError, match='bound'):
        identity.bind_root('b', '/Projects')
    store.close()


def test_concurrent_device_initialization_is_stable(tmp_path):
    from memory_hub.sync.identity import get_device_id
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert len(set(pool.map(lambda _: get_device_id(tmp_path), range(12)))) == 1


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows byte-range locking')
def test_empty_device_lock_reports_contention_and_can_be_reacquired(tmp_path):
    import msvcrt

    from memory_hub.config import InstanceLock

    lock = InstanceLock(tmp_path, filename='device-identity.lock')
    with lock.path.open('x+b') as owner:
        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            with pytest.raises(RuntimeError, match='already running'), lock:
                pytest.fail('A second handle acquired an already locked byte')
        finally:
            msvcrt.locking(owner.fileno(), msvcrt.LK_UNLCK, 1)
            if lock.file and not lock.file.closed:
                lock.file.close()

    with lock:
        assert lock.file and not lock.file.closed


def test_duplicate_text_in_separate_sessions_gets_distinct_sync_ids(tmp_path):
    from memory_hub.sync.identity import SyncIdentity
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('p', [])
    for session in ('a', 'b'):
        store.add_message(pid, session, 'codex', '1', 'user', 'identical', source='synthetic', position=0)
    identity = SyncIdentity(store)
    ids = [identity.message_id(row[0]) for row in store.db.execute('SELECT id FROM messages').fetchall()]
    assert len(set(ids)) == 2
    store.close()


def test_message_deletion_preserves_sync_identity_without_blocking_delete(tmp_path):
    from memory_hub.sync.identity import SyncIdentity
    store = HubStore(tmp_path / 'hub.sqlite3')
    pid = store.create_project('p', [])
    store.add_message(pid, 'chat', 'codex', '1', 'user', 'delete me', source='synthetic', position=0)
    mid = store.db.execute('SELECT id FROM messages').fetchone()[0]
    identity = SyncIdentity(store)
    ident = identity.message_id(mid)
    store.delete_messages(pid, [mid])
    assert store.status()['messages'] == 0
    assert identity.message_id(mid) == ident
    store.close()


def test_explicit_rename_and_root_remap_preserve_global_id(tmp_path):
    from memory_hub.sync.identity import ProjectRegistry, SyncIdentity
    cloud = ProjectRegistry(tmp_path / 'cloud.sqlite3')
    gid = cloud.resolve_global_project('personal', 'old')
    cloud.rename_project(gid, 'personal', 'renamed')
    assert cloud.resolve_global_project('personal', 'renamed') == gid
    store = HubStore(tmp_path / 'hub.sqlite3')
    identity = SyncIdentity(store)
    identity.bind_root('personal', '/old/location')
    identity.remap_root('personal', '/new/location')
    assert identity.resolve_path('/new/location/renamed', cloud) == gid
    other = cloud.resolve_global_project('personal', 'taken')
    with pytest.raises(ValueError):
        cloud.rename_project(gid, 'personal', 'TAKEN')
    assert cloud.resolve_global_project('personal', 'taken') == other
    assert cloud.resolve_global_project('personal', 'renamed') == gid
    store.close()


def test_sync_writes_read_device_identity_once_per_store(tmp_path, monkeypatch):
    from contextlib import closing
    from pathlib import Path
    from memory_hub.sync.identity import SyncIdentity

    with closing(HubStore(tmp_path / 'hub.db')) as hub:
        project = hub.create_project('P', [])
        SyncIdentity(hub).bind_project(project, 'global')
        reads = []
        original = Path.read_text

        def counted(path, *args, **kwargs):
            if path == tmp_path / 'device.json':
                reads.append(path)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'read_text', counted)
        queries = []
        hub.db.set_trace_callback(queries.append)
        try:
            with hub.transaction():
                for index in range(100):
                    hub.add_message(project, 'session', 'codex', str(index), 'user', 'synthetic',
                                    source='synthetic', position=index)
        finally:
            hub.db.set_trace_callback(None)
        registrations = [q for q in queries if q.startswith('INSERT OR IGNORE INTO sync_devices')]
        print(f'100 synced writes: device_file_reads={len(reads)}, device_registrations={len(registrations)}')
        assert reads == []
        assert registrations == []
        assert hub.db.execute('SELECT count(*) FROM sync_outbox').fetchone()[0] == 200
