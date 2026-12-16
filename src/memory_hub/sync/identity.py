"""Explicit project bindings and stable identities, independent of message primary keys."""
from contextlib import closing
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import time
import unicodedata
from uuid import UUID, uuid4


def get_device_id(directory):
    # This file is deliberately outside database backups and contains no credential.
    # Imported here: config -> collector -> store -> sync.identity is a module cycle.
    from ..config import InstanceLock
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 5
    lock = InstanceLock(directory, filename='device-identity.lock')
    while True:
        try:
            lock.__enter__()
            break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.02)
    try:
        path = directory / 'device.json'
        if path.exists():
            value = json.loads(path.read_text(encoding='utf-8'))['device_id']
            return str(UUID(value))
        value = str(uuid4())
        pending = directory / 'device.pending'
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'device_id': value}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(path)
        return value
    finally:
        lock.__exit__(None, None, None)


def normalized_key(root_id, relative_path):
    if not isinstance(root_id, str) or not root_id.strip():
        raise ValueError('root_id must be nonempty')
    if not isinstance(relative_path, str) or not relative_path or '\x00' in relative_path:
        raise ValueError('relative path is required')
    text = unicodedata.normalize('NFC', relative_path.replace('\\', '/'))
    if text.startswith('/') or PureWindowsPath(text).drive or '..' in text.split('/'):
        raise ValueError('project path must be relative without traversal')
    return unicodedata.normalize('NFC', root_id.strip()), str(PurePosixPath(text))


class ProjectRegistry:
    """Server-side project identity registry; task 3 will expose this over HTTP.

    Each call owns a connection, so concurrent registrations use SQLite's unique
    constraint and write lock rather than a process-local check-then-insert.
    """
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS global_projects(global_id TEXT PRIMARY KEY,root_id TEXT NOT NULL,relative_path TEXT NOT NULL,case_key TEXT NOT NULL,UNIQUE(root_id,relative_path),UNIQUE(root_id,case_key))')
            db.commit()

    def resolve_global_project(self, root_id: str, relative_path: str) -> str:
        root_id, relative_path = normalized_key(root_id, relative_path)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT global_id,relative_path FROM global_projects WHERE root_id=? AND case_key=?',
                             (root_id, relative_path.casefold())).fetchone()
            if row:
                if row[1] != relative_path:
                    raise ValueError('case conflict requires explicit confirmation')
                return row[0]
            ident = str(uuid4())
            db.execute('INSERT INTO global_projects VALUES(?,?,?,?)',
                       (ident, root_id, relative_path, relative_path.casefold()))
            return ident

    def rename_project(self, global_id: str, root_id: str, relative_path: str) -> None:
        root_id, relative_path = normalized_key(root_id, relative_path)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            try:
                changed = db.execute(
                    'UPDATE global_projects SET root_id=?,relative_path=?,case_key=? WHERE global_id=?',
                    (root_id, relative_path, relative_path.casefold(), global_id)).rowcount
            except sqlite3.IntegrityError as exc:
                raise ValueError('project path or case conflict requires confirmation') from exc
            if not changed:
                raise ValueError('global project does not exist')


def absolute_path(value):
    text = unicodedata.normalize('NFC', value.replace('\\', '/'))
    cls = PureWindowsPath if PureWindowsPath(text).drive else PurePosixPath
    path = cls(text)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('local root must be an absolute path without traversal')
    return path


class SyncIdentity:
    def __init__(self, store):
        self.store = store
        self.device_id = store.local_device_id
        store._ensure_local_device()

    def bind_root(self, root_id: str, local_root: str) -> None:
        root_id, _ = normalized_key(root_id, '.')
        path = absolute_path(local_root).as_posix()
        with self.store.transaction():
            current = self.store.db.execute('SELECT local_root FROM sync_roots WHERE root_id=?', (root_id,)).fetchone()
            if current and current[0] != path:
                raise ValueError('logical root already bound; explicit remapping required')
            other = self.store.db.execute('SELECT root_id FROM sync_roots WHERE local_root=?', (path,)).fetchone()
            if other and other[0] != root_id:
                raise ValueError('local root already bound to another logical root')
            self.store.db.execute('INSERT OR IGNORE INTO sync_roots VALUES(?,?)', (root_id, path))

    def remap_root(self, root_id: str, local_root: str) -> None:
        root_id, _ = normalized_key(root_id, '.')
        path = absolute_path(local_root).as_posix()
        with self.store.transaction():
            try:
                changed = self.store.db.execute('UPDATE sync_roots SET local_root=? WHERE root_id=?',
                                               (path, root_id)).rowcount
            except sqlite3.IntegrityError as exc:
                raise ValueError('local root already bound') from exc
            if not changed:
                raise ValueError('logical root does not exist')

    def resolve_path(self, directory: str, registry: ProjectRegistry) -> str:
        path = absolute_path(directory)
        matches = []
        with self.store.lock:
            for row in self.store.db.execute('SELECT root_id,local_root FROM sync_roots'):
                root = absolute_path(row['local_root'])
                if type(root) is type(path) and path.is_relative_to(root):
                    matches.append((row['root_id'], path.relative_to(root).as_posix()))
        if len(matches) != 1:
            raise ValueError('ambiguous or unbound local project path')
        return registry.resolve_global_project(*matches[0])

    def bind_project(self, local_id: str, global_id: str) -> None:
        if not isinstance(global_id, str) or not global_id.strip():
            raise ValueError('global project ID is required')
        with self.store.transaction():
            self.store._project(local_id)
            row = self.store.db.execute('SELECT global_id FROM sync_projects WHERE local_id=?', (local_id,)).fetchone()
            if row and row[0] != global_id:
                raise ValueError('project already bound; explicit remapping required')
            self.store.db.execute('INSERT OR IGNORE INTO sync_projects VALUES(?,?)', (local_id, global_id))
            if self.global_project(local_id) != global_id:
                raise ValueError('global project already bound to another local project')

    def global_project(self, local_id: str) -> str | None:
        with self.store.lock:
            row = self.store.db.execute('SELECT global_id FROM sync_projects WHERE local_id=?', (local_id,)).fetchone()
            return row[0] if row else None

    def _entity_id(self, table, local_table, local_id):
        with self.store.transaction():
            # Keep identities after local deletion for future sync tombstones.
            existing = self.store.db.execute(f'SELECT global_id FROM {table} WHERE local_id=?', (local_id,)).fetchone()
            if existing:
                return existing[0]
            if not self.store.db.execute(f'SELECT 1 FROM {local_table} WHERE id=?', (local_id,)).fetchone():
                raise ValueError('local entity does not exist')
            self.store._ensure_local_device()
            self.store.db.execute(f'INSERT OR IGNORE INTO {table} VALUES(?,?,?)',
                                  (local_id, str(uuid4()), self.device_id))
            return self.store.db.execute(f'SELECT global_id FROM {table} WHERE local_id=?', (local_id,)).fetchone()[0]

    def session_id(self, local_id: str) -> str:
        return self._entity_id('sync_sessions', 'sessions', local_id)

    def message_id(self, local_id: str) -> str:
        return self._entity_id('sync_messages', 'messages', local_id)
