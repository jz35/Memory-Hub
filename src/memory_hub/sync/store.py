"""Transactional outgoing operations and remote imports sharing the HubStore lock."""
import hashlib
import json
from uuid import uuid4

from .identity import SyncIdentity
from .protocol import SyncOperation, archive_entity


def _syncable_session(session_id):
    return session_id.startswith(('codex:', 'cursor:'))


def queue_schema(db):
    for sql in (
        'CREATE TABLE IF NOT EXISTS sync_outbox(seq INTEGER PRIMARY KEY AUTOINCREMENT,op_id TEXT UNIQUE NOT NULL,body TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS sync_applied_ops(op_id TEXT PRIMARY KEY,digest TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS sync_message_metadata(local_id TEXT PRIMARY KEY,source_order INTEGER NOT NULL)',
        'CREATE TABLE IF NOT EXISTS sync_cursor(slot INTEGER PRIMARY KEY CHECK(slot=1),value TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS sync_tombstones(entity_id TEXT PRIMARY KEY,project_id TEXT NOT NULL)',
    ):
        db.execute(sql)


def remote_unbound(db):
    """Remote projects with parked records and no local binding yet."""
    return [{'global_id': r[0], 'messages': r[1]} for r in db.execute(
        "SELECT global_project_id,count(DISTINCT entity_id) FROM sync_parked WHERE kind='message.upsert' "
        'AND global_project_id NOT IN (SELECT global_id FROM sync_projects) '
        'GROUP BY global_project_id ORDER BY global_project_id')]


class SyncStore:
    def __init__(self, store):
        self.store = store
        self.identity = SyncIdentity(store)

    def enqueue(self, op: SyncOperation) -> None:
        body = op.encode()
        with self.store.transaction():
            row = self.store.db.execute('SELECT body FROM sync_outbox WHERE op_id=?', (op.op_id,)).fetchone()
            if row and row[0] != body:
                raise ValueError('operation ID conflict')
            self.store.db.execute('INSERT OR IGNORE INTO sync_outbox(op_id,body) VALUES(?,?)', (op.op_id, body))

    def pending(self, limit: int) -> list[SyncOperation]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('limit must be 1-100')
        with self.store.lock:
            return [SyncOperation(**json.loads(r[0])) for r in self.store.db.execute(
                'SELECT body FROM sync_outbox ORDER BY seq LIMIT ?', (limit,))]

    def acknowledge(self, op_ids: list[str]) -> None:
        with self.store.transaction():
            self.store.db.executemany('DELETE FROM sync_outbox WHERE op_id=?', [(v,) for v in op_ids])

    def cursor(self, archives=False):
        table = 'sync_archive_cursor' if archives else 'sync_cursor'
        with self.store.lock:
            row = self.store.db.execute(f'SELECT value FROM {table} WHERE slot=1').fetchone()
            return row[0] if row else None

    def emit(self, project, entity, kind, revision, payload):
        self.enqueue(SyncOperation(1, str(uuid4()), self.identity.device_id,
                                   project, entity, kind, revision, payload))

    def migrate_exclusions(self, local_project: str) -> int:
        """Convert only exclusions whose session has one provable project.

        Deleted-only or multi-project legacy sessions remain local exclusions:
        old schema has no evidence to assign their deletions safely.
        """
        with self.store.transaction():
            project = self.identity.global_project(local_project)
            if not project:
                return 0
            db = self.store.db
            count = 0
            for exclusion in db.execute('SELECT * FROM exclusions').fetchall():
                if not _syncable_session(exclusion['session_id']):
                    continue
                projects = [r[0] for r in db.execute(
                    'SELECT DISTINCT project_id FROM messages WHERE session_id=?', (exclusion['session_id'],))]
                if projects != [local_project]:
                    continue
                mid = hashlib.sha256(f"{exclusion['session_id']}\0{exclusion['native_key']}".encode()).hexdigest()[:32]
                mapping = db.execute('SELECT global_id FROM sync_messages WHERE local_id=?', (mid,)).fetchone()
                entity = mapping[0] if mapping else str(uuid4())
                if db.execute('SELECT 1 FROM sync_tombstones WHERE entity_id=?', (entity,)).fetchone():
                    continue
                if not mapping:
                    self.store._ensure_local_device()
                    db.execute('INSERT INTO sync_messages VALUES(?,?,?)', (mid, entity, self.identity.device_id))
                self._tombstone(entity, project)
                self.emit(project, entity, 'message.delete', 1, {})
                count += 1
            return count

    def capture(self, mid):
        db = self.store.db
        row = db.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone()
        # Version 1 peers accept Codex and Cursor sessions only.
        if not _syncable_session(row['session_id']):
            return
        project = self.identity.global_project(row['project_id'])
        if not project:
            return
        sid = self.identity.session_id(row['session_id'])
        session = db.execute('SELECT * FROM sessions WHERE id=?', (row['session_id'],)).fetchone()
        self.emit(project, sid, 'session.upsert', 1, {'tool': session['tool']})
        entity = self.identity.message_id(mid)
        payload = {key: row[key] for key in ('role', 'text', 'timestamp', 'collected_at', 'source', 'position')}
        payload.update(session_id=sid, order=row['seq'], evidence=json.loads(row['evidence']))
        self.emit(project, entity, 'message.upsert', row['revision'], payload)

    def capture_archive(self, row):
        if row['session_id'] and not _syncable_session(row['session_id']):
            return
        project = self.identity.global_project(row['project_id'])
        if not project:
            return
        session = self.identity.session_id(row['session_id']) if row['session_id'] else None
        entity = archive_entity(project, session)
        # Preserve the original identity on a bind, retry, or server restore.
        op_id = f"{entity}:{row['device_id']}:{row['revision']}"
        self.enqueue(SyncOperation(1, op_id, row['device_id'], project, entity,
                                   'archive.set', row['revision'],
                                   {'archived': bool(row['archived']), 'session_id': session}))

    def publish_archives(self, local_project=None):
        where = 'a.device_id=?'
        args = [self.identity.device_id]
        if local_project is not None:
            where += ' AND a.project_id=?'
            args.append(local_project)
        for row in self.store.db.execute(
            'SELECT a.* FROM archive_states a JOIN sync_projects p ON p.local_id=a.project_id '
            'WHERE ' + where + ' ORDER BY a.update_seq', args,
        ).fetchall():
            self.capture_archive(row)

    def delete(self, row):
        if not _syncable_session(row['session_id']):
            return
        project = self.identity.global_project(row['project_id'])
        if not project:
            return
        entity = self.identity.message_id(row['id'])
        self._tombstone(entity, project)
        self.emit(project, entity, 'message.delete', row['revision'] + 1, {})

    def _tombstone(self, entity, project):
        db = self.store.db
        old = db.execute('SELECT project_id FROM sync_tombstones WHERE entity_id=?', (entity,)).fetchone()
        if old and old[0] != project:
            raise ValueError('entity changed project')
        db.execute('INSERT OR IGNORE INTO sync_tombstones VALUES(?,?)', (entity, project))
        # Do not keep deleted text in an unsent operation.
        db.execute("DELETE FROM sync_outbox WHERE json_extract(body,'$.entity_id')=?", (entity,))

    def republish(self) -> None:
        """Offer this device's acknowledged records and known deletions again.

        A restored server lacks everything acknowledged after its snapshot. The
        server acknowledges identical revisions without publishing duplicates.
        """
        with self.store.transaction():
            db = self.store.db
            queued = {r[0] for r in db.execute("SELECT json_extract(body,'$.entity_id') FROM sync_outbox")}
            for row in db.execute(
                    'SELECT m.id,i.global_id FROM messages m JOIN sync_messages i ON i.local_id=m.id '
                    'JOIN sync_projects p ON p.local_id=m.project_id WHERE i.device_id=? ORDER BY m.seq',
                    (self.identity.device_id,)).fetchall():
                if row['global_id'] not in queued:
                    self.capture(row['id'])
            for row in db.execute(
                    'SELECT entity_id,project_id FROM sync_tombstones '
                    'WHERE project_id IN (SELECT global_id FROM sync_projects)').fetchall():
                if row['entity_id'] not in queued:
                    self.emit(row['project_id'], row['entity_id'], 'message.delete', 1, {})
            self.publish_archives()

    def _active_projects(self, archives=False):
        # Bindings without client state come from direct store use and stay active.
        return {r[0] for r in self.store.db.execute(
            'SELECT p.global_id FROM sync_projects p JOIN projects j ON j.id=p.local_id '
            'LEFT JOIN sync_project_state s ON s.local_id=p.local_id '
            'WHERE (j.enabled=1 OR ?) AND coalesce(s.enabled,1)=1', (archives,))}

    def _archive_session(self, op):
        session = op.payload['session_id']
        if session is None:
            return ''
        row = self.store.db.execute('SELECT local_id FROM sync_sessions WHERE global_id=?', (session,)).fetchone()
        return row[0] if row else None

    def _record(self, op, body):
        digest = hashlib.sha256(body.encode()).hexdigest()
        seen = self.store.db.execute('SELECT digest FROM sync_applied_ops WHERE op_id=?', (op.op_id,)).fetchone()
        if seen:
            if seen[0] != digest:
                raise ValueError('operation ID conflict')
            return False
        self._apply(op)
        self.store.db.execute('INSERT INTO sync_applied_ops VALUES(?,?)', (op.op_id, digest))
        return True

    def _park(self, op, body):
        db = self.store.db
        if op.kind == 'message.delete':
            # Do not keep deleted text while waiting for a project binding.
            db.execute("DELETE FROM sync_parked WHERE entity_id=? AND kind!='message.delete'", (op.entity_id,))
        elif db.execute("SELECT 1 FROM sync_parked WHERE entity_id=? AND kind='message.delete'",
                        (op.entity_id,)).fetchone() or db.execute(
                'SELECT 1 FROM sync_tombstones WHERE entity_id=?', (op.entity_id,)).fetchone():
            return
        db.execute('INSERT OR IGNORE INTO sync_parked(op_id,global_project_id,entity_id,kind,body) '
                   'VALUES(?,?,?,?,?)', (op.op_id, op.global_project_id, op.entity_id, op.kind, body))

    def apply_parked(self) -> int:
        """Import parked operations whose project is now bound and active, in server order."""
        with self.store.transaction():
            db = self.store.db
            active = self._active_projects()
            archive_projects = self._active_projects(archives=True)
            count = 0
            for row in db.execute('SELECT seq,global_project_id,kind,body FROM sync_parked ORDER BY seq').fetchall():
                archive = row['kind'] == 'archive.set'
                if row['global_project_id'] not in (archive_projects if archive else active):
                    continue
                op = SyncOperation(**json.loads(row['body']))
                if archive and self._archive_session(op) is None:
                    continue
                self._record(op, row['body'])
                db.execute('DELETE FROM sync_parked WHERE seq=?', (row['seq'],))
                count += 1
            return count

    def apply_batch(self, ops: list[SyncOperation], cursor: str, archives=False) -> None:
        """Apply active-project operations and park the rest so the cursor can advance."""
        if not isinstance(cursor, str):
            raise ValueError('cursor must be a string')
        with self.store.transaction():
            self.apply_parked()
            active = self._active_projects(archives)
            for op in ops:
                if (op.kind == 'archive.set') != archives:
                    raise ValueError('operation in wrong sync stream')
                body = op.encode()
                if op.global_project_id in active and (not archives or self._archive_session(op) is not None):
                    self._record(op, body)
                elif not self.store.db.execute('SELECT 1 FROM sync_applied_ops WHERE op_id=?',
                                               (op.op_id,)).fetchone():
                    self._park(op, body)
            table = 'sync_archive_cursor' if archives else 'sync_cursor'
            self.store.db.execute(f'INSERT OR REPLACE INTO {table} VALUES(1,?)', (cursor,))

    def _apply(self, op):
        db = self.store.db
        project = db.execute('SELECT local_id FROM sync_projects WHERE global_id=?', (op.global_project_id,)).fetchone()
        if not project:
            raise ValueError('unbound sync project')
        pid = project[0]
        if op.kind == 'archive.set':
            self.store.archives.apply(pid, self._archive_session(op), op.payload['archived'],
                                      op.revision, op.device_id)
            return
        db.execute('INSERT OR IGNORE INTO sync_devices VALUES(?)', (op.device_id,))
        if op.kind == 'session.upsert':
            existing = db.execute('SELECT * FROM sync_sessions WHERE global_id=?', (op.entity_id,)).fetchone()
            if existing:
                if existing['device_id'] != op.device_id:
                    raise ValueError('session owner conflict')
                return
            tool = op.payload['tool']
            if tool not in ('codex', 'cursor'):
                raise ValueError('unsupported source tool')
            sid = f'{tool}:sync-{op.entity_id}'
            db.execute(
                'INSERT INTO sessions(id,tool,source_session_id) VALUES(?,?,?)',
                (sid, tool, 'sync-' + op.entity_id),
            )
            db.execute('INSERT INTO sync_sessions VALUES(?,?,?)', (sid, op.entity_id, op.device_id))
            return
        mapping = db.execute('SELECT * FROM sync_messages WHERE global_id=?', (op.entity_id,)).fetchone()
        row = db.execute('SELECT * FROM messages WHERE id=?', (mapping['local_id'],)).fetchone() if mapping else None
        if row and row['project_id'] != pid:
            raise ValueError('entity changed project')
        tombstone = db.execute('SELECT project_id FROM sync_tombstones WHERE entity_id=?', (op.entity_id,)).fetchone()
        if tombstone and tombstone[0] != op.global_project_id:
            raise ValueError('entity changed project')
        if op.kind == 'message.delete':
            self._tombstone(op.entity_id, op.global_project_id)
            if row:
                self.store.delete_messages(pid, [row['id']], _sync_import=True)
            return
        if mapping and mapping['device_id'] != op.device_id:
            raise ValueError('message owner conflict')
        if tombstone or (row and row['revision'] >= op.revision):
            return
        p = op.payload
        session = db.execute('SELECT s.* FROM sessions s JOIN sync_sessions i ON i.local_id=s.id '
                             'WHERE i.global_id=? AND i.device_id=?', (p['session_id'], op.device_id)).fetchone()
        if not session:
            raise ValueError('missing source session')
        if row and row['session_id'] != session['id']:
            raise ValueError('message changed session')
        mid = self.store.add_message(pid, session['source_session_id'], session['tool'], row['native_key'] if row else op.entity_id,
                                    p['role'], p['text'], source=p['source'], position=p['position'],
                                    timestamp=p['timestamp'], evidence=p['evidence'], _sync_import=True)
        if mid is None:
            return  # Existing local exclusion always wins.
        db.execute('UPDATE messages SET revision=?,collected_at=? WHERE id=?', (op.revision, p['collected_at'], mid))
        db.execute('INSERT OR IGNORE INTO sync_messages VALUES(?,?,?)', (mid, op.entity_id, op.device_id))
        db.execute('INSERT OR REPLACE INTO sync_message_metadata VALUES(?,?)', (mid, p['order']))
