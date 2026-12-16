"""Opt-in, bounded async transport over the transactional local queue.

All HTTP awaits happen outside HubStore locks. The worker cancels this task before
the local database closes; there is no network executor thread left behind.
"""
import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
import hashlib
import ipaddress
import json
import os
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from ..common import utcnow
from .protocol import SyncOperation
from .devices import device_profiles, validated_name
from .store import remote_unbound

MAX_BODY = 1024 * 1024
MAX_UPLOAD = 32 * MAX_BODY
CHUNK_SIZE = 262144
BACKFILL_BATCHES = 10
# Leaves the rest of the 30-second cycle limit for the final pull.
WORK_BUDGET = 15


async def _local_io(function, *args):
    # A database call may be waiting on the collector. Keep the HTTP loop
    # responsive and drain the call before cancellation can close the store.
    worker = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


def validated_url(value, allow_loopback_http=False):
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError('invalid sync server address') from None
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ('', '/') or (port is not None and not 1 <= port <= 65535)):
        raise ValueError('sync server must be an origin without credentials or path')
    loopback = parsed.hostname == 'localhost'
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        pass
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and allow_loopback_http and loopback):
        raise ValueError('HTTPS is required; HTTP is allowed only for explicit loopback testing')
    return value.rstrip('/')


def _protect(data, decrypt=False):
    """Windows credentials are bound to the current OS user using DPAPI."""
    if os.name != 'nt':
        return data
    # Windows-only modules; ctypes.wintypes is not importable on every platform.
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    method = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not method(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError('could not access protected sync credential')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


@dataclass
class SyncSettings:
    base_url: str
    token: str = field(repr=False)
    enabled: bool = False
    allow_loopback_http: bool = False

    def save(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        validated_url(self.base_url, self.allow_loopback_http)
        if not isinstance(self.token, str) or not self.token.strip():
            raise ValueError('independent cloud credential is required')
        for name, data in (
            ('sync.token', _protect(self.token.encode('utf-8'))),
            ('sync.json', json.dumps({'base_url': self.base_url, 'enabled': self.enabled,
                                     'allow_loopback_http': self.allow_loopback_http}).encode()),
        ):
            pending = directory / (name + '.pending')
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(directory / name)
            if os.name != 'nt':
                (directory / name).chmod(0o600)

    @classmethod
    def load(cls, directory):
        directory = Path(directory)
        if not (directory / 'sync.json').exists():
            return None
        values = json.loads((directory / 'sync.json').read_text(encoding='utf-8'))
        if not isinstance(values, dict) or type(values.get('enabled')) is not bool:
            raise ValueError('invalid sync settings')
        token = _protect((directory / 'sync.token').read_bytes(), decrypt=True).decode('utf-8')
        settings = cls(token=token, **values)
        validated_url(settings.base_url, settings.allow_loopback_http)
        if not token.strip():
            raise ValueError('sync credential missing')
        return settings


@dataclass
class SyncResult:
    uploaded: int = 0
    downloaded: int = 0
    pending: int = 0
    error: str | None = None
    more: bool = False

    def public(self):
        return asdict(self)


class ClientError(Exception):
    def __init__(self, category):
        self.category = category
        super().__init__(category)


class SyncClient:
    def __init__(self, hub, base_url, token, *, http=None, allow_loopback_http=False):
        self.hub = hub
        self.base_url = validated_url(base_url, allow_loopback_http)
        if not isinstance(token, str) or not token.strip():
            raise ValueError('sync credential required')
        self.token = token
        self.local = hub.sync_store
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5),
                                               follow_redirects=False, trust_env=False)
        self._serial = asyncio.Lock()
        self._closed = False
        self.device_names_supported = None
        self.device_names_error = None
        with hub.transaction():
            state = self._state()
            if state.get('base_url', self.base_url) != self.base_url:
                raise ValueError('sync server changed; reconcile existing identity and cursor first')
            state['base_url'] = self.base_url
            self._save(state)

    def _state(self):
        with self.hub.lock:
            row = self.hub.db.execute('SELECT body FROM sync_client_state WHERE slot=1').fetchone()
            return json.loads(row[0]) if row else {}

    def _save(self, state):
        with self.hub.transaction():
            self.hub.db.execute('INSERT OR REPLACE INTO sync_client_state VALUES(1,?)', (json.dumps(state),))

    def _write(self, sql, args):
        with self.hub.transaction():
            self.hub.db.execute(sql, args)

    def _pending_query(self, allow_archives=True):
        query = (' FROM sync_outbox o JOIN sync_projects p ON p.global_id=json_extract(o.body,\'$.global_project_id\') '
                 'JOIN sync_project_state s ON s.local_id=p.local_id JOIN projects j ON j.id=p.local_id '
                 'WHERE s.enabled=1 AND ')
        archive = "json_extract(o.body,'$.kind')='archive.set'"
        return query + (f'(j.enabled=1 OR {archive}) ' if allow_archives else f'j.enabled=1 AND NOT ({archive}) ')

    def _pending(self, limit=100):
        with self.hub.lock:
            return [SyncOperation(**json.loads(r[0])) for r in self.hub.db.execute(
                'SELECT o.body' + self._pending_query() + 'ORDER BY o.seq LIMIT ?', (limit,))]

    def _pending_ids(self, allow_archives=True):
        with self.hub.lock:
            return [r[0] for r in self.hub.db.execute(
                'SELECT o.op_id' + self._pending_query(allow_archives) + 'ORDER BY o.seq LIMIT 100')]

    def _operation(self, op_id):
        with self.hub.lock:
            row = self.hub.db.execute('SELECT body FROM sync_outbox WHERE op_id=?', (op_id,)).fetchone()
            return SyncOperation(**json.loads(row[0])) if row else None

    def _foreign_pending(self):
        with self.hub.lock:
            return self.hub.db.execute('SELECT 1' + self._pending_query()
                                       + 'AND json_extract(o.body,\'$.device_id\')!=? LIMIT 1',
                                       (self.local.identity.device_id,)).fetchone() is not None

    def _pending_count(self):
        with self.hub.lock:
            return self.hub.db.execute('SELECT count(*)' + self._pending_query()).fetchone()[0]

    def status(self):
        state = self._state()
        with self.hub.lock:
            remaining = self.hub.db.execute(
                'SELECT count(*) FROM messages m JOIN sync_project_state s ON s.local_id=m.project_id '
                'WHERE s.enabled=1 AND m.seq>s.scanned AND m.seq<=s.boundary').fetchone()[0]
            unbound = remote_unbound(self.hub.db)
        error = state.get('error')
        return {'state': 'halted' if state.get('halted') else ('error' if error else 'ready'),
                'error': error, 'pending': self._pending_count(), 'backfill_remaining': remaining,
                'last_success': state.get('last_success'), 'remote_unbound': unbound,
                'device_names_supported': self.device_names_supported, 'device_names_error': self.device_names_error}

    async def _sync_device_names(self, status):
        self.device_names_supported = status.get('device_names') is True
        self.device_names_error = None
        if not self.device_names_supported:
            return
        try:
            async with asyncio.timeout(5):
                await self._exchange_device_names()
        except ClientError as exc:
            self.device_names_error = exc.category
        except (httpx.TransportError, TimeoutError):
            self.device_names_error = 'network'
        except (ValueError, TypeError, KeyError):
            self.device_names_error = 'protocol'

    async def _exchange_device_names(self):
        await _local_io(device_profiles, self.hub)
        result = await self._request('GET', '/v1/devices')
        rows = result.get('devices')
        if not isinstance(rows, list) or len(rows) > 5000:
            raise ClientError('protocol')
        names = []
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get('device_id'), str)
                    or not 1 <= len(row['device_id']) <= 128 or not isinstance(row.get('name'), str)):
                raise ClientError('protocol')
            names.append((row['device_id'], validated_name(row['name']) if row['name'] else ''))
        await _local_io(self._remember_device_names, names)
        for profile in await _local_io(device_profiles, self.hub):
            if not profile['pending']:
                continue
            data = {k: profile[k] for k in ('device_id', 'name')}
            result = await self._request('POST', '/v1/devices/name', data=data)
            if result != data:
                raise ClientError('protocol')
            await _local_io(self._write, 'UPDATE device_names SET pending=0 WHERE device_id=? AND name=?',
                            (data['device_id'], data['name']))

    def _remember_device_names(self, names):
        with self.hub.transaction():
            self.hub.db.executemany('INSERT INTO device_names VALUES(?,?,0) ON CONFLICT(device_id) '
                                    'DO UPDATE SET name=excluded.name,pending=0 '
                                    "WHERE device_names.pending!=1 AND excluded.name!=''", names)

    def enable_project(self, local_id, global_id, include_history=True):
        if type(include_history) is not bool:
            raise ValueError('include_history must be a boolean')
        with self.hub.transaction():
            self.local.identity.bind_project(local_id, global_id)
            existing = self.hub.db.execute('SELECT 1 FROM sync_project_state WHERE local_id=?', (local_id,)).fetchone()
            if not existing and not include_history:
                self.hub.db.execute('DELETE FROM sync_outbox WHERE json_extract(body,\'$.global_project_id\')=? '
                                    'AND json_extract(body,\'$.kind\') IN (\'session.upsert\',\'message.upsert\')',
                                    (global_id,))
            boundary = self.hub.db.execute('SELECT coalesce(max(seq),0) FROM messages').fetchone()[0]
            self.hub.db.execute('INSERT INTO sync_project_state VALUES(?,1,?,?) '
                                'ON CONFLICT(local_id) DO UPDATE SET enabled=1',
                                (local_id, boundary, 0 if include_history else boundary))
            self.local.migrate_exclusions(local_id)
            self.local.publish_archives(local_id)
            self.local.apply_parked()

    def pause_project(self, local_id):
        with self.hub.transaction():
            self.hub.db.execute('UPDATE sync_project_state SET enabled=0 WHERE local_id=?', (local_id,))

    def backfill(self, limit=100):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('backfill limit must be 1-100')
        with self.hub.transaction():
            rows = self.hub.db.execute(
                'SELECT m.id,m.seq,m.project_id FROM messages m '
                'JOIN sync_project_state s ON s.local_id=m.project_id JOIN projects p ON p.id=m.project_id '
                'WHERE s.enabled=1 AND p.enabled=1 AND m.seq>s.scanned AND m.seq<=s.boundary '
                'ORDER BY m.seq LIMIT ?', (limit,)).fetchall()
            for row in rows:
                mapping = self.hub.db.execute('SELECT * FROM sync_messages WHERE local_id=?', (row['id'],)).fetchone()
                owner = self.hub.db.execute(
                    'SELECT s.device_id FROM sync_sessions s JOIN messages m ON m.session_id=s.local_id WHERE m.id=?',
                    (row['id'],)).fetchone()
                remote = ((mapping and mapping['device_id'] != self.local.identity.device_id)
                          or (owner and owner[0] != self.local.identity.device_id))
                queued = mapping and self.hub.db.execute(
                    'SELECT 1 FROM sync_outbox WHERE json_extract(body,\'$.entity_id\')=? LIMIT 1',
                    (mapping['global_id'],)).fetchone()
                deleted = mapping and self.hub.db.execute(
                    'SELECT 1 FROM sync_tombstones WHERE entity_id=?', (mapping['global_id'],)).fetchone()
                if not remote and not queued and not deleted:
                    self.local.capture(row['id'])
                self.hub.db.execute('UPDATE sync_project_state SET scanned=? WHERE local_id=?',
                                    (row['seq'], row['project_id']))
            # Deleted rows can leave gaps; finish once no surviving row remains.
            self.hub.db.execute('UPDATE sync_project_state SET scanned=boundary WHERE enabled=1 AND NOT EXISTS '
                                '(SELECT 1 FROM messages m WHERE m.project_id=sync_project_state.local_id '
                                'AND m.seq>scanned AND m.seq<=boundary)')
        return len(rows)

    async def _request(self, method, path, *, data=None, raw=None, cap=MAX_BODY, auth=True):
        headers = {'Authorization': 'Bearer ' + self.token} if auth else {}
        if data is not None:
            raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8')
            if len(raw) > MAX_BODY:
                raise ClientError('size_limit')
            headers['Content-Type'] = 'application/json'
        async with self.http.stream(method, self.base_url + path, headers=headers,
                                    content=raw, follow_redirects=False, timeout=10) as response:
            if not 200 <= response.status_code < 300:
                category = {401: 'authentication', 403: 'permission', 409: 'conflict',
                            413: 'size_limit', 404: 'not_found', 410: 'deleted', 507: 'server_paused'}.get(
                                response.status_code, 'server' if response.status_code >= 500 else 'protocol')
                raise ClientError(category)
            body = bytearray()
            async for part in response.aiter_bytes():
                if len(body) + len(part) > cap:
                    raise ClientError('protocol')
                body.extend(part)
        if path.startswith('/v1/operations/'):
            return bytes(body)
        try:
            value = json.loads(body)
        except (ValueError, UnicodeError):
            raise ClientError('protocol') from None
        if not isinstance(value, dict):
            raise ClientError('protocol')
        return value

    async def resolve_project(self, root_id, relative_path):
        result = await self._request('POST', '/v1/projects/resolve',
                                     data={'root_id': root_id, 'relative_path': relative_path})
        value = result.get('global_project_id')
        if not isinstance(value, str) or not value:
            raise ClientError('protocol')
        return value

    async def enroll(self, code):
        result = await self._request('POST', '/v1/devices/enroll', data={
            'code': code, 'device_id': self.local.identity.device_id}, auth=False)
        if result.get('device_id') != self.local.identity.device_id or not isinstance(result.get('token'), str):
            raise ClientError('protocol')
        self.token = result['token']
        return self.token

    async def _server_status(self):
        status = await self._request('GET', '/v1/sync/status')
        if status.get('protocol_version') != 1 or not isinstance(status.get('epoch'), str) or not status['epoch']:
            raise ClientError('protocol')
        if type(status.get('uploads_paused')) is not bool:
            raise ClientError('protocol')
        return status

    async def _upload(self, ops, progress):
        expected = {o.op_id for o in ops}
        result = await self._request('POST', '/v1/sync/push',
                                     data={'operations': [json.loads(o.encode()) for o in ops]})
        await _local_io(self._ack, result, expected, progress)

    def _ack(self, response, expected, progress):
        ack = response.get('acknowledged')
        if not isinstance(ack, list) or any(not isinstance(v, str) for v in ack) or set(ack) != expected:
            raise ClientError('protocol')
        with self.hub.transaction():
            self.local.acknowledge(ack)
            self.hub.db.executemany('DELETE FROM sync_upload_state WHERE op_id=?', [(i,) for i in ack])
        progress.uploaded += len(expected)

    def _saved_upload(self, op_id):
        with self.hub.lock:
            return self.hub.db.execute('SELECT upload_id,digest,next_chunk FROM sync_upload_state WHERE op_id=?',
                                       (op_id,)).fetchone()

    async def _large_upload(self, op, progress):
        raw = op.encode().encode('utf-8')
        if len(raw) > MAX_UPLOAD:
            raise ClientError('size_limit')
        digest = hashlib.sha256(raw).hexdigest()
        saved = await _local_io(self._saved_upload, op.op_id)
        uid = saved['upload_id'] if saved and saved['digest'] == digest else None
        next_chunk = saved['next_chunk'] if uid else 0
        if uid:
            # Commit first: a previous commit may have succeeded with a lost ACK.
            # Incomplete uploads return 409 and retain the same manifest/chunks.
            try:
                response = await self._request('POST', f'/v1/uploads/{quote(uid, safe="")}/commit')
                return await _local_io(self._ack, response, {op.op_id}, progress)
            except ClientError as exc:
                if exc.category == 'not_found':
                    uid = None  # Expired manifest; server cleanup releases its quota.
                    next_chunk = 0
                elif exc.category != 'conflict':
                    raise
        if not uid:
            result = await self._request('POST', '/v1/uploads', data={
                'global_project_id': op.global_project_id, 'entity_id': op.entity_id,
                'size': len(raw), 'sha256': digest})
            uid = result.get('upload_id')
            if not isinstance(uid, str) or not uid or result.get('chunk_size') != CHUNK_SIZE:
                raise ClientError('protocol')
            await _local_io(self._write, 'INSERT OR REPLACE INTO sync_upload_state(op_id,upload_id,digest) VALUES(?,?,?)',
                            (op.op_id, uid, digest))
        uid = quote(uid, safe='')
        for index in range(next_chunk, (len(raw) + CHUNK_SIZE - 1) // CHUNK_SIZE):
            offset = index * CHUNK_SIZE
            await self._request('PUT', f'/v1/uploads/{uid}/chunks/{index}', raw=raw[offset:offset+CHUNK_SIZE])
            await _local_io(self._write, 'UPDATE sync_upload_state SET next_chunk=? WHERE op_id=?',
                            (index + 1, op.op_id))
        response = await self._request('POST', f'/v1/uploads/{uid}/commit')
        await _local_io(self._ack, response, {op.op_id}, progress)

    def _prepare_download(self, ident, epoch, size, digest):
        with self.hub.transaction():
            saved = self.hub.db.execute('SELECT epoch,size,digest FROM sync_download_state WHERE op_id=?', (ident,)).fetchone()
            if saved and tuple(saved) != (epoch, size, digest):
                self.hub.db.execute('DELETE FROM sync_download_chunks WHERE op_id=?', (ident,))
            self.hub.db.execute('INSERT OR REPLACE INTO sync_download_state VALUES(?,?,?,?)',
                                (ident, epoch, size, digest))
            return self.hub.db.execute('SELECT count(*) FROM sync_download_chunks WHERE op_id=?', (ident,)).fetchone()[0]

    def _download_body(self, ident):
        with self.hub.lock:
            return b''.join(r[0] for r in self.hub.db.execute(
                'SELECT data FROM sync_download_chunks WHERE op_id=? ORDER BY idx', (ident,)))

    async def _hydrate(self, item, epoch):
        if not isinstance(item, dict):
            raise ClientError('protocol')
        if 'download' not in item:
            op = SyncOperation(**item)
            op.encode()
            return op
        size, count, ident = item.get('size'), item.get('chunks'), item.get('download')
        if (type(size) is not int or not 1 <= size <= MAX_UPLOAD or type(count) is not int
                or count != (size + CHUNK_SIZE - 1) // CHUNK_SIZE or item.get('epoch') != epoch
                or not isinstance(ident, str) or not ident or not isinstance(item.get('sha256'), str)):
            raise ClientError('protocol')
        next_chunk = await _local_io(self._prepare_download, ident, epoch, size, item['sha256'])
        for i in range(next_chunk, count):
            try:
                part = await self._request('GET', f'/v1/operations/{quote(ident, safe="")}/chunks/{i}?epoch={quote(epoch, safe="")}', cap=CHUNK_SIZE)
            except ClientError as exc:
                if exc.category == 'not_found':
                    await _local_io(self._discard_download, ident)
                raise
            if len(part) != min(CHUNK_SIZE, size-i*CHUNK_SIZE):
                raise ClientError('integrity')
            await _local_io(self._write, 'INSERT INTO sync_download_chunks VALUES(?,?,?)', (ident, i, part))
        body = await _local_io(self._download_body, ident)
        if hashlib.sha256(body).hexdigest() != item['sha256']:
            await _local_io(self._discard_download, ident)
            raise ClientError('integrity')
        try:
            op = SyncOperation(**json.loads(body))
            op.encode()
        except (ValueError, TypeError, UnicodeError):
            await _local_io(self._discard_download, ident)
            raise ClientError('integrity') from None
        if op.op_id != ident:
            await _local_io(self._discard_download, ident)
            raise ClientError('integrity')
        return op

    def _discard_download(self, ident):
        with self.hub.transaction():
            self.hub.db.execute('DELETE FROM sync_download_chunks WHERE op_id=?', (ident,))
            self.hub.db.execute('DELETE FROM sync_download_state WHERE op_id=?', (ident,))

    def _apply_page(self, ops, cursor, progress, archives=False):
        with self.hub.transaction():
            if archives:
                self.local.apply_batch(ops, cursor, archives=True)
            else:
                self.local.apply_batch(ops, cursor)
            # A page is completely hydrated before its cursor commits. Purge
            # fragments including those of operations removed by a deletion.
            self.hub.db.execute('DELETE FROM sync_download_chunks')
            self.hub.db.execute('DELETE FROM sync_download_state')
        progress.downloaded += len(ops)

    async def _pull(self, epoch, result, archives=False):
        """Return whether the server still has pages after this bounded pull."""
        for _ in range(10):
            cursor = await _local_io(self.local.cursor, archives)
            path = '/v1/sync/pull?limit=100' + ('&cursor=' + quote(cursor, safe='') if cursor else '')
            if archives:
                path += '&stream=archives'
            page = await self._request('GET', path)
            if (not isinstance(page.get('operations'), list) or len(page['operations']) > 100
                    or not isinstance(page.get('cursor'), str) or not page['cursor'].startswith(epoch + ':')
                    or type(page.get('has_more')) is not bool):
                raise ClientError('protocol')
            try:
                ops = [await self._hydrate(o, epoch) for o in page['operations']]
            except ClientError as exc:
                if exc.category == 'not_found':
                    continue  # Deleted during hydration; refetch without advancing cursor.
                raise
            await _local_io(self._apply_page, ops, page['cursor'], result, archives)
            if not page['has_more']:
                return False
        return True

    def _prepare_upload_batch(self, pending):
        batch = []
        batch_size = len(b'{"operations": []}')
        while pending:
            op = self._operation(pending[0])
            if op is None:
                pending.popleft()
                continue
            encoded_size = len(op.encode().encode('utf-8'))
            candidate_size = batch_size + encoded_size + (2 if batch else 0)
            if batch and candidate_size > MAX_BODY:
                # Leave this ID queued and reread it after the network call.
                break
            pending.popleft()
            if candidate_size > MAX_BODY:
                return batch, (op, encoded_size)
            batch.append(op)
            batch_size = candidate_size
        return batch, None

    async def _push_round(self, epoch, result, allow_archives=True):
        """Upload up to one queue page; return how many operations were acknowledged."""
        before = result.uploaded
        pending = deque(await _local_io(self._pending_ids, allow_archives))
        while pending:
            batch, large = await _local_io(self._prepare_upload_batch, pending)
            if batch:
                await self._upload(batch, result)
            if large is None:
                continue
            op, encoded_size = large
            if encoded_size > MAX_UPLOAD:
                result.error = 'size_limit'
                continue
            try:
                await self._large_upload(op, result)
            except ClientError as exc:
                if exc.category != 'deleted':
                    raise
                # Delete may race our initial pull. Preserve the
                # pending operation until a real tombstone applies.
                await self._pull(epoch, result)
                if await _local_io(self._operation, op.op_id) is not None:
                    raise
        return result.uploaded - before

    async def sync_once(self):
        async with self._serial:
            if self._closed:
                raise RuntimeError('sync client closed')
            result = SyncResult()
            state = await _local_io(self._state)
            try:
                if state.get('halted'):
                    raise ClientError(state['halted'] if isinstance(state['halted'], str) else 'epoch_changed')
                if await _local_io(self._foreign_pending):
                    state['halted'] = 'identity_reconciliation_required'
                    await _local_io(self._save, state)
                    raise ClientError('identity_reconciliation_required')
                async with asyncio.timeout(30):
                    status = await self._server_status()
                    if state.get('epoch') and state['epoch'] != status['epoch']:
                        state['halted'] = True
                        await _local_io(self._save, state)
                        raise ClientError('epoch_changed')
                    state['epoch'] = status['epoch']
                    await _local_io(self._save, state)
                    await self._sync_device_names(status)
                    if status['uploads_paused']:
                        raise ClientError('server_paused')
                    # Fetch global deletes before sending an offline revision. A
                    # deleted large operation otherwise gets 410 forever and can
                    # prevent the very pull that would remove it from the queue.
                    more = await self._pull(status['epoch'], result)
                    allow_archives = status.get('archive_states') is True
                    deadline = asyncio.get_running_loop().time() + WORK_BUDGET
                    for _ in range(BACKFILL_BATCHES):
                        scanned = await _local_io(self.backfill)
                        sent = await self._push_round(status['epoch'], result, allow_archives)
                        if not scanned and not sent:
                            break
                        if asyncio.get_running_loop().time() >= deadline:
                            more = True
                            break
                    else:
                        more = True
                    more = await self._pull(status['epoch'], result) or more
                    if allow_archives:
                        more = await self._pull(status['epoch'], result, archives=True) or more
                    result.more = more
                    if result.error is None:
                        state['last_success'] = utcnow()
            except ClientError as exc:
                result.error = exc.category
                if exc.category == 'conflict':
                    # A restore can race the initial status request. Never reset cursor here.
                    try:
                        async with asyncio.timeout(5):
                            current = await self._server_status()
                            if current['epoch'] != state.get('epoch'):
                                state['halted'] = True
                                result.error = 'epoch_changed'
                    except (ClientError, httpx.TransportError, TimeoutError):
                        pass
            except (TimeoutError, httpx.TimeoutException):
                result.error = 'timeout'
            except httpx.TransportError:
                result.error = 'offline'
            except (ValueError, TypeError, KeyError, UnicodeError):
                result.error = 'protocol'
            except Exception:
                result.error = 'local'
            state['error'] = result.error
            await _local_io(self._save, state)
            result.pending = await _local_io(self._pending_count)
            return result

    async def resume_after_reconciliation(self, *, deletions_reconciled=False):
        if deletions_reconciled is not True:
            raise ValueError('explicit deletion and pending queue reconciliation is required')
        async with self._serial:
            if self._foreign_pending():
                raise ValueError('foreign-source queue requires operator reconciliation; ownership cannot be reassigned')
            status = await self._server_status()
            if status['uploads_paused']:
                raise ValueError('server reconciliation must finish before client recovery')
            with self.hub.transaction():
                state = self._state()
                state.update(epoch=status['epoch'], halted=False, error=None)
                self.hub.db.execute('DELETE FROM sync_cursor')
                self.hub.db.execute('DELETE FROM sync_archive_cursor')
                self.hub.db.execute('DELETE FROM sync_upload_state')
                self.hub.db.execute('DELETE FROM sync_download_chunks')
                self.hub.db.execute('DELETE FROM sync_download_state')
                self.local.republish()
                self._save(state)

    async def aclose(self):
        async with self._serial:
            self._closed = True
            await self.http.aclose()
