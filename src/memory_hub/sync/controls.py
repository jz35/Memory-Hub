"""Browser-only sync administration; credentials never leave this process."""
import asyncio
import json
import secrets
import time

import httpx

from .client import ClientError, SyncClient, SyncSettings
from .identity import normalized_key
from .devices import device_profiles, rename_device
from .store import remote_unbound
from .worker import SyncWorker


class ControlError(ValueError):
    """A locally authored message safe to display in a browser."""


class SyncControls:
    def __init__(self, runtime, config):
        self.runtime, self.config = runtime, config
        self.lock = asyncio.Lock()
        self.previews = {}

    def status(self):
        hub = self.runtime.store
        client = self.runtime.sync.client
        settings = None
        try:
            settings = SyncSettings.load(self.config.data_dir)
        except (ValueError, TypeError, KeyError, OSError):
            pass
        state = client.status() if client else {'state': 'paused' if settings else
                                                 self.runtime.sync.state}
        if not client:
            with hub.lock:
                saved = hub.db.execute('SELECT body FROM sync_client_state WHERE slot=1').fetchone()
                saved = json.loads(saved[0]) if saved else {}
                pending = hub.db.execute('SELECT count(*) FROM sync_outbox').fetchone()[0]
                remaining = hub.db.execute(
                    'SELECT count(*) FROM messages m JOIN sync_project_state s ON s.local_id=m.project_id '
                    'WHERE s.enabled=1 AND m.seq>s.scanned AND m.seq<=s.boundary').fetchone()[0]
                state.update(pending=pending, backfill_remaining=remaining, last_success=saved.get('last_success'),
                             error=saved.get('error'), remote_unbound=remote_unbound(hub.db))
        with hub.lock:
            projects = []
            for row in hub.db.execute(
                'SELECT p.id,p.name,p.enabled,b.global_id,coalesce(s.enabled,0) AS sync_enabled '
                ' ,(s.local_id IS NOT NULL) AS sync_configured FROM projects p LEFT JOIN sync_projects b ON b.local_id=p.id '
                'LEFT JOIN sync_project_state s ON s.local_id=p.id ORDER BY p.name,p.id'):
                paths = [r[0] for r in hub.db.execute('SELECT path FROM paths WHERE project_id=?', (row['id'],))]
                devices = [r[0] for r in hub.db.execute(
                    'SELECT DISTINCT coalesce(i.device_id,?) FROM messages m '
                    'LEFT JOIN sync_messages i ON i.local_id=m.id WHERE m.project_id=?',
                    (hub.local_device_id, row['id']))]
                projects.append({**dict(row), 'paths': paths, 'devices': devices})
        return {**state, 'base_url': settings.base_url if settings else '',
                'device_id': hub.local_device_id, 'projects': projects, 'devices': device_profiles(hub)}

    def _client(self):
        client = self.runtime.sync.client
        if not client:
            raise ControlError('请先连接服务器或继续同步')
        return client

    def _estimate(self, pid):
        hub = self.runtime.store
        hub._project(pid)
        rows = hub.db.execute(
            'SELECT m.text,m.evidence FROM messages m LEFT JOIN sync_messages i ON i.local_id=m.id '
            'WHERE m.project_id=? AND (i.device_id IS NULL OR i.device_id=?)',
            (pid, hub.local_device_id)).fetchall()
        # Conservative payload estimate, not a network transfer or disk usage promise.
        size = sum(len(json.dumps(dict(r), ensure_ascii=False).encode('utf-8')) + 1024 for r in rows)
        return len(rows), size

    async def perform(self, body):
        async with self.lock:
            try:
                return await self._perform(body)
            except httpx.TimeoutException:
                raise ControlError('连接超时，请检查服务器后重试') from None
            except httpx.TransportError:
                raise ControlError('网络连接失败，请检查服务器后重试') from None

    async def _perform(self, body):
        operation = body.get('operation')
        hub = self.runtime.store
        if operation == 'rename_device':
            try:
                rename_device(hub, body.get('device_id'), body.get('name'))
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        elif operation == 'connect':
            if self.runtime.sync.client or SyncSettings.load(self.config.data_dir):
                raise ControlError('设备已配对；请使用继续同步，切换服务器需要先对账')
            with hub.lock:
                previous = hub.db.execute('SELECT body FROM sync_client_state WHERE slot=1').fetchone()
            candidate = None
            try:
                candidate = SyncClient(hub, body['base_url'], 'pending-enrollment')
                token = await candidate.enroll(body['code'])
                candidate.token = token
                SyncSettings(candidate.base_url, token, enabled=True).save(self.config.data_dir)
            except BaseException as exc:
                if candidate:
                    await candidate.aclose()
                    with hub.transaction():
                        if previous:
                            hub.db.execute('INSERT OR REPLACE INTO sync_client_state VALUES(1,?)', (previous[0],))
                        else:
                            hub.db.execute('DELETE FROM sync_client_state WHERE slot=1')
                if not isinstance(exc, (ClientError, ValueError, TypeError, KeyError, OSError, httpx.HTTPError)):
                    raise
                category = (exc.category if isinstance(exc, ClientError) else
                            'timeout' if isinstance(exc, httpx.TimeoutException) else
                            'network' if isinstance(exc, httpx.TransportError) else 'configuration')
                raise ControlError('连接未完成：' + category) from None
            self.runtime.sync.client = candidate
            self.runtime.sync.worker = SyncWorker(candidate)
            self.runtime.sync.worker.start()
        elif operation == 'pause':
            settings = SyncSettings.load(self.config.data_dir)
            if not settings:
                raise ControlError('尚未连接同步服务器')
            worker = self.runtime.sync.worker
            if worker:
                await worker.stop()
            client = self.runtime.sync.client
            if client:
                await client.aclose()
            self.runtime.sync.client = None
            self.runtime.sync.worker = None
            settings.enabled = False
            settings.save(self.config.data_dir)
        elif operation == 'resume':
            if not self.runtime.sync.client:
                settings = SyncSettings.load(self.config.data_dir)
                if not settings:
                    raise ControlError('尚未连接同步服务器')
                candidate = SyncClient(hub, settings.base_url, settings.token,
                                       allow_loopback_http=settings.allow_loopback_http)
                try:
                    settings.enabled = True
                    settings.save(self.config.data_dir)
                except OSError:
                    await candidate.aclose()
                    raise ControlError('无法保存同步配置') from None
                self.runtime.sync.client = candidate
                self.runtime.sync.worker = SyncWorker(candidate)
                self.runtime.sync.worker.start()
        elif operation == 'run':
            self._client()
            await self.runtime.sync.worker.sync_now()
        elif operation == 'preview':
            client = self._client()
            pid = body['project_id']
            root, relative = normalized_key(body['root_id'], body['relative_path'])
            with hub.lock:
                count, size = self._estimate(pid)
            try:
                gid = await client.resolve_project(root, relative)
            except ClientError as exc:
                raise ControlError('项目登记未完成：' + exc.category) from None
            with hub.lock:
                bound = client.local.identity.global_project(pid)
                other = hub.db.execute('SELECT local_id FROM sync_projects WHERE global_id=?', (gid,)).fetchone()
                if (bound and bound != gid) or (other and other[0] != pid):
                    raise ControlError('项目绑定冲突，不会覆盖现有对应关系')
                paths = [r[0] for r in hub.db.execute('SELECT path FROM paths WHERE project_id=?', (pid,))]
            self.previews = {k: v for k, v in self.previews.items() if v['expires'] > time.monotonic()}
            if len(self.previews) >= 100:
                raise ControlError('预览过多，请稍后重试')
            key = secrets.token_urlsafe(24)
            result = {'preview_id': key, 'project_id': pid, 'global_id': gid, 'paths': paths,
                      'root_id': root, 'relative_path': relative, 'messages': count, 'estimated_bytes': size}
            self.previews[key] = {**result, 'expires': time.monotonic()+300}
            return result
        elif operation == 'enable':
            client = self._client()
            preview = self.previews.get(body.get('preview_id'))
            if body.get('confirm') is not True or type(body.get('include_history')) is not bool:
                raise ControlError('请确认项目对应关系并明确历史范围')
            if not preview or preview['expires'] <= time.monotonic():
                raise ControlError('预览已失效，请重新检查项目对应关系')
            async with client._serial:
                with hub.lock:
                    count, size = self._estimate(preview['project_id'])
                    if (count, size) != (preview['messages'], preview['estimated_bytes']):
                        raise ControlError('历史记录已变化，请重新预览后启用')
                    client.enable_project(preview['project_id'], preview['global_id'], body['include_history'])
            self.previews.pop(body['preview_id'], None)
        elif operation in ('pause_project', 'resume_project'):
            client = self._client()
            pid = body['project_id']
            async with client._serial:
                with hub.lock:
                    hub._project(pid)
                    gid = client.local.identity.global_project(pid)
                    configured = hub.db.execute('SELECT 1 FROM sync_project_state WHERE local_id=?', (pid,)).fetchone()
                    if not gid or not configured:
                        raise ControlError('请先预览并确认项目绑定')
                    if operation == 'pause_project':
                        client.pause_project(pid)
                    else:
                        client.enable_project(pid, gid)
        else:
            raise ControlError('不支持的同步操作')
        return self.status()
