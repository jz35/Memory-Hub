"""SQLite synchronization log with transactional authorization and receipts."""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import tempfile
import time
from uuid import uuid4

from ..config import InstanceLock
from ..sync.identity import normalized_key
from ..sync.devices import validated_name
from ..sync.protocol import SyncOperation

MAX_BODY = 1024 * 1024
CHUNK_SIZE = 262144
MAX_UPLOAD = 32 * MAX_BODY


class SyncError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def digest(value):
    return hashlib.sha256(value).hexdigest()


class ServerStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.process_lock = InstanceLock(self.path.parent, filename=self.path.name + '.lock')
        self.process_lock.__enter__()
        try:
            self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA secure_delete=ON')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS meta(epoch TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS recovery(paused INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS session_projects(session TEXT,project TEXT,PRIMARY KEY(session,project));
                CREATE TABLE IF NOT EXISTS uploads(id TEXT PRIMARY KEY,device TEXT,project TEXT,entity TEXT,size INTEGER,digest TEXT,expires REAL,op_id TEXT);
                CREATE TABLE IF NOT EXISTS chunks(upload TEXT,idx INTEGER,data BLOB,PRIMARY KEY(upload,idx));
                CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY,account TEXT,token TEXT UNIQUE,scope TEXT,revoked INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS device_names(device_id TEXT PRIMARY KEY,name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pairings(hash TEXT PRIMARY KEY,account TEXT,scope TEXT,expires REAL);
                CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,account TEXT,root TEXT,path TEXT,casekey TEXT,UNIQUE(account,root,casekey));
                CREATE TABLE IF NOT EXISTS entities(id TEXT PRIMARY KEY,project TEXT,owner TEXT,kind TEXT,revision INTEGER,payload_digest TEXT,session TEXT,deleted INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS operations(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE,account TEXT,project TEXT,entity TEXT,digest TEXT,body BLOB);
                CREATE INDEX IF NOT EXISTS operations_entity ON operations(entity);
                CREATE INDEX IF NOT EXISTS operations_account_seq ON operations(account,seq);
                CREATE INDEX IF NOT EXISTS uploads_entity ON uploads(entity);
                CREATE INDEX IF NOT EXISTS uploads_device ON uploads(device);
            ''')
            if not self.db.execute('SELECT 1 FROM meta').fetchone():
                self.db.execute('INSERT INTO meta VALUES(?)', (str(uuid4()),))
            if not self.db.execute('SELECT 1 FROM recovery').fetchone():
                self.db.execute('INSERT INTO recovery VALUES(0)')
        except BaseException:
            self.process_lock.__exit__()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()
        self.process_lock.__exit__()

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise

    @property
    def epoch(self):
        return self.db.execute('SELECT epoch FROM meta').fetchone()[0]

    def create_pairing(self, account, projects=None, ttl=300):
        if not isinstance(account, str) or not account or not 0 <= ttl <= 600:
            raise ValueError('invalid account or pairing lifetime')
        with self.transaction() as db:
            if projects is not None:
                if not isinstance(projects, list) or not all(isinstance(p, str) for p in projects):
                    raise ValueError('invalid project scope')
                for p in projects:
                    if not db.execute('SELECT 1 FROM projects WHERE id=? AND account=?', (p, account)).fetchone():
                        raise ValueError('project outside account')
            code = secrets.token_urlsafe(24)
            db.execute('DELETE FROM pairings WHERE expires<=?', (time.time(),))
            db.execute('INSERT INTO pairings VALUES(?,?,?,?)',
                       (digest(code.encode()), account, json.dumps(projects), time.time()+ttl))
            return code

    def enroll(self, code, device_id):
        if not isinstance(code, str) or not isinstance(device_id, str) or not 1 <= len(device_id) <= 128:
            raise ValueError('invalid enrollment')
        with self.transaction() as db:
            row = db.execute('SELECT * FROM pairings WHERE hash=? AND expires>?', (digest(code.encode()), time.time())).fetchone()
            if not row:
                raise SyncError(401, 'invalid or expired pairing')
            if db.execute('SELECT 1 FROM devices WHERE id=?', (device_id,)).fetchone():
                raise SyncError(409, 'device already enrolled')
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO devices(id,account,token,scope) VALUES(?,?,?,?)',
                       (device_id, row['account'], digest(token.encode()), row['scope']))
            db.execute('DELETE FROM pairings WHERE hash=?', (row['hash'],))
            return {'device_id': device_id, 'token': token}

    def revoke(self, device_id):
        with self.transaction() as db:
            db.execute('UPDATE devices SET revoked=1 WHERE id=?', (device_id,))
            db.execute('DELETE FROM chunks WHERE upload IN (SELECT id FROM uploads WHERE device=?)', (device_id,))
            db.execute('DELETE FROM uploads WHERE device=?', (device_id,))

    def device_profiles(self, device):
        rows = self.db.execute('SELECT d.id,n.name FROM devices d LEFT JOIN device_names n ON n.device_id=d.id '
                               'WHERE d.account=? ORDER BY d.id LIMIT 5001', (device['account'],)).fetchall()
        if len(rows) > 5000:
            raise SyncError(413, 'too many device profiles')
        return {'devices': [{'device_id': r['id'], 'name': r['name'] or ''} for r in rows]}

    def rename_device(self, device, device_id, name):
        name = validated_name(name)
        if not isinstance(device_id, str) or not self.db.execute(
                'SELECT 1 FROM devices WHERE id=? AND account=?', (device_id, device['account'])).fetchone():
            raise SyncError(403, 'device outside account')
        self.db.execute('INSERT INTO device_names VALUES(?,?) '
                        'ON CONFLICT(device_id) DO UPDATE SET name=excluded.name', (device_id, name))
        return {'device_id': device_id, 'name': name}

    def authenticate(self, token):
        row = self.db.execute('SELECT * FROM devices WHERE token=? AND revoked=0', (digest(token.encode()),)).fetchone()
        if not row:
            raise SyncError(401, 'invalid device credential')
        return row

    def authorize(self, device, project):
        scope = json.loads(device['scope'])
        if (scope is not None and project not in scope) or not self.db.execute(
                'SELECT 1 FROM projects WHERE id=? AND account=?', (project, device['account'])).fetchone():
            raise SyncError(403, 'project outside device scope')

    def resolve(self, device, root_id, relative_path):
        root, path = normalized_key(root_id, relative_path)
        row = self.db.execute('SELECT * FROM projects WHERE account=? AND root=? AND casekey=?',
                              (device['account'], root, path.casefold())).fetchone()
        if row:
            self.authorize(device, row['id'])
            if row['path'] != path:
                raise SyncError(409, 'case conflict requires confirmation')
            return row['id']
        if json.loads(device['scope']) is not None:
            raise SyncError(403, 'restricted device cannot register projects')
        ident = str(uuid4())
        self.db.execute('INSERT INTO projects VALUES(?,?,?,?,?)', (ident, device['account'], root, path, path.casefold()))
        return ident

    def push(self, device, operations):
        if not isinstance(operations, list) or not 1 <= len(operations) <= 100:
            raise ValueError('batch must contain 1-100 operations')
        if self.paused:
            raise SyncError(409, 'uploads paused pending recovery reconciliation')
        acknowledged = []
        for item in operations:
            op = SyncOperation(**item)
            body = op.encode().encode()
            if op.device_id != device['id']:
                raise SyncError(403, 'device identity mismatch')
            self.authorize(device, op.global_project_id)
            seen = self.db.execute('SELECT digest,account FROM operations WHERE id=?', (op.op_id,)).fetchone()
            if seen:
                if seen['account'] != device['account'] or seen['digest'] != digest(body):
                    raise SyncError(409, 'operation ID conflict')
            else:
                visible = self.apply(op)
                self.db.execute('INSERT INTO operations(id,account,project,entity,digest,body) VALUES(?,?,?,?,?,?)',
                                (op.op_id, device['account'], op.global_project_id, op.entity_id, digest(body), body if visible else None))
            acknowledged.append(op.op_id)
        return {'acknowledged': acknowledged}

    def apply(self, op):
        row = self.db.execute('SELECT * FROM entities WHERE id=?', (op.entity_id,)).fetchone()
        kind = op.kind.split('.')[0]
        if row and (row['kind'] != kind or kind != 'session' and row['project'] != op.global_project_id):
            raise SyncError(409, 'entity identity conflict')
        if kind == 'archive':
            return self.apply_archive(op, row)
        if op.kind == 'message.delete':
            if op.payload:
                raise ValueError('deletion payload must be empty')
            if not row:
                self.db.execute('INSERT INTO entities VALUES(?,?,?,?,?,?,?,1)',
                                (op.entity_id, op.global_project_id, None, kind, op.revision, None, None))
            else:
                self.db.execute('UPDATE entities SET deleted=1,payload_digest=NULL WHERE id=?', (op.entity_id,))
            self.db.execute('UPDATE operations SET body=NULL WHERE entity=? AND body IS NOT NULL', (op.entity_id,))
            self.db.execute('DELETE FROM chunks WHERE upload IN (SELECT id FROM uploads WHERE entity=?)', (op.entity_id,))
            self.db.execute('DELETE FROM uploads WHERE entity=?', (op.entity_id,))
            return True
        if row and row['owner'] is not None and row['owner'] != op.device_id:
            raise SyncError(409, 'entity owner conflict')
        if row and row['deleted']:
            return False
        payload_digest = digest(json.dumps(op.payload, sort_keys=True).encode())
        if row and row['revision'] == op.revision and row['payload_digest'] != payload_digest:
            raise SyncError(409, 'revision conflict')
        session, linked = None, False
        if kind == 'session':
            if set(op.payload) != {'tool'} or op.payload['tool'] not in ('codex', 'cursor'):
                raise ValueError('unsupported source tool')
            linked = self.db.execute('INSERT OR IGNORE INTO session_projects VALUES(?,?)',
                                     (op.entity_id, op.global_project_id)).rowcount == 1
        else:
            p = op.payload
            if (set(p) != {'session_id', 'role', 'text', 'timestamp', 'collected_at', 'source', 'position', 'order', 'evidence'}
                    or not all(isinstance(p[k], str) for k in ('session_id', 'role', 'text', 'collected_at', 'source'))
                    or p['timestamp'] is not None and not isinstance(p['timestamp'], str)
                    or not isinstance(p['evidence'], dict)
                    or type(p['order']) is not int or p['order'] < 0
                    or type(p['position']) is not int or p['position'] < 0):
                raise ValueError('invalid message payload')
            session = p['session_id']
            parent = self.db.execute('SELECT * FROM entities WHERE id=?', (session,)).fetchone()
            if not parent or parent['kind'] != 'session' or parent['owner'] != op.device_id or not self.db.execute(
                    'SELECT 1 FROM session_projects WHERE session=? AND project=?', (session, op.global_project_id)).fetchone():
                raise SyncError(409, 'missing source session')
            if row and row['session'] != session:
                raise SyncError(409, 'message changed session')
        if not row:
            self.db.execute('INSERT INTO entities VALUES(?,?,?,?,?,?,?,0)',
                            (op.entity_id, op.global_project_id, op.device_id, kind, op.revision, payload_digest, session))
            return True
        if op.revision > row['revision']:
            self.db.execute('UPDATE entities SET revision=?,payload_digest=? WHERE id=?',
                            (op.revision, payload_digest, op.entity_id))
            return True
        # Retries and post-restore republishing add nothing new to download, except
        # a session's first appearance in another project.
        return linked

    def apply_archive(self, op, row):
        # A project member may organize conversations originating on any device.
        version = (op.revision, op.device_id)
        payload_digest = digest(json.dumps(op.payload, sort_keys=True).encode())
        if row:
            previous = (row['revision'], row['owner'])
            if version == previous and row['payload_digest'] != payload_digest:
                raise SyncError(409, 'archive revision conflict')
            if version <= previous:
                return False
        self.db.execute(
            'INSERT INTO entities VALUES(?,?,?,?,?,?,NULL,0) ON CONFLICT(id) DO UPDATE SET '
            'owner=excluded.owner,revision=excluded.revision,payload_digest=excluded.payload_digest',
            (op.entity_id, op.global_project_id, op.device_id, 'archive', op.revision, payload_digest),
        )
        return True

    def pull(self, device, cursor=None, limit=100, stream='messages'):
        if self.paused:
            raise SyncError(409, 'recovery reconciliation required')
        if not 1 <= limit <= 100:
            raise ValueError('limit must be 1-100')
        if stream not in ('messages', 'archives'):
            raise ValueError('unsupported sync stream')
        seq = 0
        if cursor:
            epoch, number = cursor.rsplit(':', 1)
            if epoch != self.epoch:
                raise SyncError(409, 'epoch changed; reconciliation required')
            seq = int(number)
            if seq < 0 or seq > self.db.execute('SELECT COALESCE(MAX(seq),0) FROM operations').fetchone()[0]:
                raise ValueError('invalid cursor')
        scope = json.loads(device['scope'])
        sql = ('SELECT seq,id,digest,length(body) AS size, '
               'CASE WHEN length(body)<=? THEN body END AS body '
               'FROM operations WHERE account=? AND seq>? AND body IS NOT NULL')
        archive_entity_exists = "EXISTS(SELECT 1 FROM entities WHERE id=operations.entity AND kind='archive')"
        sql += ' AND ' + ('NOT ' if stream == 'messages' else '') + archive_entity_exists
        args = [CHUNK_SIZE, device['account'], seq]
        if scope is not None:
            sql += ' AND project IN (' + ','.join('?' for _ in scope) + ')'
            args += scope
        rows = self.db.execute(sql + ' ORDER BY seq LIMIT ?', [*args, limit+1]).fetchall()
        selected, result, total = [], [], 0
        for row in rows[:limit]:
            if row['size'] > CHUNK_SIZE:
                value = {'download': row['id'], 'size': row['size'], 'sha256': row['digest'],
                         'chunks': (row['size'] + CHUNK_SIZE - 1)//CHUNK_SIZE, 'epoch': self.epoch}
            else:
                value = json.loads(row['body'])
            size = len(json.dumps(value, ensure_ascii=False).encode())
            if total + size > MAX_BODY - 4096:
                break
            selected.append(row)
            result.append(value)
            total += size
        return {'operations': result,
                'cursor': f'{self.epoch}:{selected[-1]["seq"] if selected else seq}', 'has_more': len(rows)>len(selected)}

    @property
    def paused(self):
        return bool(self.db.execute('SELECT paused FROM recovery').fetchone()[0])

    def cleanup(self, now=None):
        with self.transaction() as db:
            db.execute('DELETE FROM chunks WHERE upload IN (SELECT id FROM uploads WHERE expires<=?)', (time.time() if now is None else now,))
            db.execute('DELETE FROM uploads WHERE expires<=?', (time.time() if now is None else now,))

    def start_upload(self, device, global_project_id, entity_id, size, sha256):
        self.authorize(device, global_project_id)
        if self.paused:
            raise SyncError(409, 'uploads paused')
        if (type(size) is not int or not 1 <= size <= MAX_UPLOAD or not isinstance(entity_id, str)
                or not entity_id or not isinstance(sha256, str) or len(sha256) != 64
                or any(c not in '0123456789abcdef' for c in sha256)):
            raise ValueError('invalid upload manifest')
        entity = self.db.execute('SELECT project,deleted,owner,kind FROM entities WHERE id=?', (entity_id,)).fetchone()
        if entity:
            if entity['project'] != global_project_id or entity['kind'] != 'message':
                raise SyncError(409, 'entity identity conflict')
            if entity['deleted']:
                raise SyncError(410, 'message globally deleted')
            if entity['owner'] != device['id']:
                raise SyncError(409, 'entity owner conflict')
        # A create response can be lost before the client learns the upload ID.
        # Reuse the exact immutable manifest before reserving more temporary quota.
        existing = self.db.execute(
            'SELECT id FROM uploads WHERE device=? AND project=? AND entity=? AND size=? AND digest=? AND expires>?',
            (device['id'], global_project_id, entity_id, size, sha256, time.time())).fetchone()
        if existing:
            return {'upload_id': existing[0], 'chunk_size': CHUNK_SIZE}
        reserved = self.db.execute('SELECT COALESCE(SUM(size),0) FROM uploads WHERE device=? AND op_id IS NULL', (device['id'],)).fetchone()[0]
        if reserved + size > 2*MAX_UPLOAD:
            raise SyncError(413, 'temporary upload quota exceeded')
        ident = str(uuid4())
        self.db.execute('INSERT INTO uploads VALUES(?,?,?,?,?,?,?,NULL)',
                        (ident, device['id'], global_project_id, entity_id, size, sha256, time.time()+3600))
        return {'upload_id': ident, 'chunk_size': CHUNK_SIZE}

    def upload(self, device, ident):
        row = self.db.execute('SELECT * FROM uploads WHERE id=? AND expires>?', (ident, time.time())).fetchone()
        if not row:
            raise SyncError(404, 'upload unavailable')
        if row['device'] != device['id']:
            raise SyncError(403, 'upload belongs to another device')
        self.authorize(device, row['project'])
        return row

    def put_chunk(self, device, ident, index, data):
        row = self.upload(device, ident)
        if row['op_id']:
            raise SyncError(409, 'upload already committed')
        count = (row['size']+CHUNK_SIZE-1)//CHUNK_SIZE
        if not 0 <= index < count or len(data) != min(CHUNK_SIZE, row['size']-index*CHUNK_SIZE):
            raise ValueError('invalid chunk index or size')
        old = self.db.execute('SELECT data FROM chunks WHERE upload=? AND idx=?', (ident,index)).fetchone()
        if old:
            if old[0] != data:
                raise SyncError(409, 'chunk conflict')
        else:
            self.db.execute('INSERT INTO chunks VALUES(?,?,?)', (ident,index,data))
        return {'stored': index}

    def commit_upload(self, device, ident):
        row = self.upload(device, ident)
        if row['op_id']:
            return {'acknowledged': [row['op_id']]}
        raw = b''.join(r[0] for r in self.db.execute('SELECT data FROM chunks WHERE upload=? ORDER BY idx', (ident,)))
        if len(raw) != row['size'] or digest(raw) != row['digest']:
            raise SyncError(409, 'incomplete upload or digest mismatch')
        value = json.loads(raw)
        if value['global_project_id'] != row['project'] or value['entity_id'] != row['entity'] or value['kind'] != 'message.upsert':
            raise ValueError('upload manifest mismatch')
        result = self.push(device, [value])
        # Canonical bytes are the public download format, identical to SyncOperation.encode().
        self.db.execute('UPDATE uploads SET op_id=? WHERE id=?', (value['op_id'], ident))
        self.db.execute('DELETE FROM chunks WHERE upload=?', (ident,))
        return result

    def download(self, device, ident, index, epoch):
        if self.paused:
            raise SyncError(409, 'recovery reconciliation required')
        if epoch != self.epoch:
            raise SyncError(409, 'epoch changed')
        row = self.db.execute('SELECT project,length(body) AS size,substr(body,?,?) AS data FROM operations WHERE id=? AND account=? AND body IS NOT NULL', (index*CHUNK_SIZE+1, CHUNK_SIZE, ident, device['account'])).fetchone()
        if not row:
            raise SyncError(404, 'operation unavailable')
        self.authorize(device, row['project'])
        if index < 0 or index*CHUNK_SIZE >= row['size']:
            raise ValueError('invalid chunk index')
        return row['data']

    def backup(self, path):
        if Path(path).resolve() == self.path.resolve():
            raise ValueError('backup must use a separate path')
        with self.lock, closing(sqlite3.connect(path)) as target:
            self.db.backup(target)

    @classmethod
    def restore(cls, path, backup):
        if Path(path).resolve() == Path(backup).resolve():
            raise ValueError('restore source must be separate')
        with cls(path) as target, closing(sqlite3.connect(f'file:{Path(backup).as_posix()}?mode=ro', uri=True)) as source:
            if source.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('invalid backup')
            expected = dict(target.db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
            actual = dict(source.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"))
            if {k: v for k, v in actual.items() if k != 'device_names'} != {
                    k: v for k, v in expected.items() if k != 'device_names'}:
                raise ValueError('incompatible backup schema')
            # The live registry is newer than any snapshot: revocations and later
            # enrollments survive. Without a live database, use the offline ledger.
            devices = target.db.execute('SELECT id,account,token,scope,revoked FROM devices').fetchall()
            names = target.db.execute('SELECT device_id,name FROM device_names').fetchall()
            # Prepare the new epoch before SQLite atomically replaces the destination.
            staging = tempfile.TemporaryDirectory(prefix='sync-restore-', dir=target.path.parent)
            staged = sqlite3.connect(Path(staging.name) / 'restore.db')
            try:
                source.backup(staged)
                with staged:
                    staged.execute('CREATE TABLE IF NOT EXISTS device_names(device_id TEXT PRIMARY KEY,name TEXT NOT NULL)')
                    staged.executemany('INSERT OR REPLACE INTO device_names VALUES(?,?)', [tuple(n) for n in names])
                    staged.execute('UPDATE meta SET epoch=?', (str(uuid4()),))
                    staged.execute('UPDATE recovery SET paused=1')
                    staged.execute('DELETE FROM chunks')
                    staged.execute('DELETE FROM uploads')
                    staged.execute('DELETE FROM pairings')
                    staged.executemany('INSERT OR REPLACE INTO devices(id,account,token,scope,revoked) '
                                       'VALUES(?,?,?,?,?)', [tuple(d) for d in devices])
                staged.backup(target.db)
            finally:
                staged.close()
                staging.cleanup()

    def resume(self):
        with self.transaction() as db:
            db.execute('UPDATE recovery SET paused=0')
