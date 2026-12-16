"""Synthetic two-device integration tests; no real records or external network."""
import asyncio
import importlib.util
import json
from contextlib import closing
from threading import Event

import httpx
import pytest

from memory_hub.storage.store import HubStore
from memory_hub.sync.client import SyncClient
from memory_hub.sync.store import SyncStore
from memory_hub.sync_server.app import create_app
from memory_hub.sync_server.store import ServerStore


def test_client_module_exists():
    assert importlib.util.find_spec('memory_hub.sync.client') is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_sync_wait_for_local_write_keeps_loop_responsive(tmp_path, monkeypatch, cancel):
    with closing(HubStore(tmp_path / 'hub.db')) as hub:
        client = SyncClient(hub, 'http://localhost', 'synthetic', allow_loopback_http=True)
        writing, release, stalled = (Event() for _ in range(3))
        save = client._save

        async def server_status():
            return {'epoch': 'fixture', 'uploads_paused': True}

        def slow_save(state):
            with hub.lock:
                writing.set()
                if not release.wait(4):
                    stalled.set()
                save(state)

        monkeypatch.setattr(client, '_server_status', server_status)
        monkeypatch.setattr(client, '_save', slow_save)
        task = asyncio.create_task(client.sync_once())
        try:
            assert await asyncio.to_thread(writing.wait, 2)
            assert not stalled.is_set(), 'local write blocked the service event loop'
            if cancel:
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done(), 'shutdown must wait for the local write'
        finally:
            release.set()
            try:
                if cancel and task.cancelling():
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert (await task).error == 'server_paused'
            finally:
                await client.aclose()


def write(hub, pid, key='one', text='artificial'):
    return hub.add_message(pid, 'synthetic-session', 'codex', key, 'tool', text,
                           source='synthetic', position=1, evidence={'call_id': 'test-call'})


async def device(tmp_path, cloud, name, transport=None):
    from memory_hub.sync.client import SyncClient
    hub = HubStore(tmp_path / name / 'hub.db')
    local = SyncStore(hub)
    http = httpx.AsyncClient(transport=transport or httpx.ASGITransport(app=create_app(cloud)))
    enrolled = await http.post('http://localhost/v1/devices/enroll', json={
        'code': cloud.create_pairing('test'), 'device_id': local.identity.device_id})
    client = SyncClient(hub, 'http://localhost', enrolled.json()['token'], http=http,
                        allow_loopback_http=True)
    pid = hub.create_project(name, [])
    gid = await client.resolve_project('synthetic-root', 'project')
    client.enable_project(pid, gid)
    return hub, pid, client


@pytest.mark.asyncio
async def test_disk_full_keeps_queue_until_capacity_returns(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from memory_hub.sync_server import app

    usage = SimpleNamespace(used=90, total=100)
    monkeypatch.setattr(app, 'disk_usage', lambda path: usage)
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        hub, project, client = await device(tmp_path, cloud, 'queued')
        try:
            write(hub, project)
            paused = await client.sync_once()
            assert paused.error == 'server_paused' and paused.pending == 2
            usage.used = 89
            resumed = await client.sync_once()
            assert resumed.error is None and resumed.uploaded == 2 and resumed.pending == 0
        finally:
            await client.aclose()
            hub.close()


@pytest.mark.asyncio
async def test_two_stores_lost_ack_restart_and_big_tool_roundtrip(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        lost = False
        app = httpx.ASGITransport(app=create_app(cloud))

        async def interrupt(request):
            nonlocal lost
            response = await app.handle_async_request(request)
            if request.url.path == '/v1/sync/push' and not lost:
                lost = True
                raise httpx.ReadTimeout('ack lost', request=request)
            return response

        a, pa, ca = await device(tmp_path, cloud, 'a', httpx.MockTransport(interrupt))
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            write(a, pa)
            first = await ca.sync_once()
            assert first.error == 'timeout' and first.pending == 2
            await ca.aclose()
            a.close()
            a = HubStore(tmp_path / 'a' / 'hub.db')
            from memory_hub.sync.client import SyncClient
            ca = SyncClient(a, 'http://localhost', ca.token,
                            http=httpx.AsyncClient(transport=app), allow_loopback_http=True)
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).downloaded == 2
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
            assert cloud.db.execute('SELECT count(*) FROM operations').fetchone()[0] == 2
            large = 'synthetic-large-tool-output ' * 50000
            write(a, pa, 'large', large)
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).error is None
            assert b.db.execute('SELECT text FROM messages ORDER BY seq DESC').fetchone()[0] == large
            assert SyncStore(b).pending(100) == []
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_import_failure_keeps_cursor_then_retry_is_atomic(tmp_path, monkeypatch):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            write(a, pa)
            await ca.sync_once()
            original = SyncStore._apply

            def crash(self, op):
                original(self, op)
                if self.store is b and op.kind == 'message.upsert':
                    raise RuntimeError('crash after inserting before cursor')

            monkeypatch.setattr(SyncStore, '_apply', crash)
            assert (await cb.sync_once()).error == 'local'
            assert SyncStore(b).cursor() is None
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
            monkeypatch.setattr(SyncStore, '_apply', original)
            assert (await cb.sync_once()).downloaded == 2
            assert (await cb.sync_once()).downloaded == 0
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_backfill_fixed_boundary_restart_updates_deletes_and_future_only(tmp_path):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        try:
            old = a.create_project('old', [])
            for i in range(120):
                write(a, old, f'old-{i}')
            gid = await ca.resolve_project('synthetic-root', 'old')
            ca.enable_project(old, gid)
            ca.backfill(limit=10)
            write(a, old, 'old-119', 'updated during backfill')
            mid = a.db.execute('SELECT id FROM messages WHERE native_key=?', ('old-118',)).fetchone()[0]
            a.delete_messages(old, [mid])
            write(a, old, 'new-after-boundary')
            await ca.aclose()
            a.close()
            a = HubStore(tmp_path / 'a' / 'hub.db')
            ca = SyncClient(a, 'http://localhost', ca.token,
                            http=httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cloud))),
                            allow_loopback_http=True)
            for _ in range(10):
                assert (await ca.sync_once()).error is None
            assert ca.status()['backfill_remaining'] == 0
            bodies = [json.loads(r[0]) for r in cloud.db.execute('SELECT body FROM operations WHERE body IS NOT NULL')]
            latest = [o for o in bodies if o['kind'] == 'message.upsert']
            assert any(o['payload']['text'] == 'updated during backfill' for o in latest)
            assert not any(o['payload']['text'] == 'artificial' and o['entity_id'] in {
                r[0] for r in a.db.execute('SELECT entity_id FROM sync_tombstones')} for o in latest)
            future = a.create_project('future-only', [])
            write(a, future, 'excluded-history')
            fg = await ca.resolve_project('synthetic-root', 'future')
            ca.enable_project(future, fg, include_history=False)
            write(a, future, 'future-write')
            await ca.sync_once()
            assert not any(b'excluded-history' in r[0] for r in cloud.db.execute('SELECT body FROM operations WHERE body IS NOT NULL'))
            assert ca.status()['pending'] == 0
        finally:
            await ca.aclose()
            a.close()


@pytest.mark.asyncio
async def test_epoch_mismatch_persists_across_restart_requires_reconciled_resume(tmp_path):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        try:
            write(a, pa)
            await ca.sync_once()
            cloud.db.execute("UPDATE meta SET epoch='restored-epoch'")
            write(a, pa, 'offline')
            assert (await ca.sync_once()).error == 'epoch_changed'
            await ca.aclose()
            a.close()
            a = HubStore(tmp_path / 'a' / 'hub.db')
            ca = SyncClient(a, 'http://localhost', ca.token,
                            http=httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cloud))),
                            allow_loopback_http=True)
            assert (await ca.sync_once()).error == 'epoch_changed'
            with pytest.raises(ValueError):
                await ca.resume_after_reconciliation(deletions_reconciled=False)
            await ca.resume_after_reconciliation(deletions_reconciled=True)
            assert (await ca.sync_once()).error is None
        finally:
            await ca.aclose()
            a.close()


@pytest.mark.asyncio
async def test_network_failure_keeps_capture_worker_cancel_stops_before_close(tmp_path):
    from memory_hub.sync.client import SyncClient
    from memory_hub.sync.worker import SyncWorker
    started = asyncio.Event()

    async def offline(request):
        started.set()
        await asyncio.Event().wait()

    hub = HubStore(tmp_path / 'local.db')
    pid = hub.create_project('synthetic', [])
    client = SyncClient(hub, 'https://sync.example.test', 'secret',
                        http=httpx.AsyncClient(transport=httpx.MockTransport(offline)))
    client.enable_project(pid, 'global-project')
    worker = SyncWorker(client)
    worker.start()
    await asyncio.wait_for(started.wait(), 2)
    write(hub, pid)
    assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
    await asyncio.wait_for(worker.stop(), 1)
    await client.aclose()
    hub.close()
    assert worker.task is None


def test_settings_tokens_are_private_independent_and_remote_http_rejected(tmp_path):
    from memory_hub.sync.client import SyncClient, SyncSettings
    from memory_hub.config import HubConfig
    config = HubConfig.initialize(tmp_path)
    settings = SyncSettings('https://sync.example.test', 'cloud-secret', enabled=True)
    settings.save(tmp_path)
    assert SyncSettings.load(tmp_path).token == 'cloud-secret'
    assert 'cloud-secret' not in (tmp_path / 'config.json').read_text()
    assert 'cloud-secret' not in repr(settings)
    assert 'cloud-secret' not in json.dumps(config.public())
    hub = HubStore(tmp_path / 'hub.db')
    try:
        for url in ['http://evil.test', 'https://user:secret@evil.test', 'https://evil.test/path',
                    'http://127.0.0.1.evil.test']:
            with pytest.raises(ValueError):
                SyncClient(hub, url, 'token', allow_loopback_http=True)
    finally:
        hub.close()


@pytest.mark.asyncio
async def test_batch_boundary_session_is_pushed_and_each_body_is_bounded(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        try:
            # Each message fits individually; session operations at the boundary must
            # not be sent through the server's message-only large-upload endpoint.
            for i in range(8):
                a.add_message(pa, f'synthetic-{i}', 'codex', str(i), 'user', 'x' * 230000,
                              source='synthetic', position=1)
            pending = ca.local.pending(100)
            # Fill the first message so its batch leaves fewer bytes than the
            # next session operation. This exercises a session at overflow.
            first = pending[1]
            payload = dict(first.payload)
            payload['text'] += 'x' * (1024*1024 - 10 - len(json.dumps({
                'operations': [json.loads(o.encode()) for o in pending[:2]]}, ensure_ascii=False).encode()))
            from dataclasses import replace
            larger = replace(first, payload=payload)
            with a.transaction():
                a.db.execute('UPDATE sync_outbox SET body=? WHERE op_id=?', (larger.encode(), first.op_id))
            assert (await ca.sync_once()).error is None
            assert cloud.db.execute('SELECT count(*) FROM operations').fetchone()[0] == 16
            assert ca.status()['pending'] == 0
        finally:
            await ca.aclose()
            a.close()


@pytest.mark.asyncio
async def test_conflict_then_status_offline_is_classified_without_escaping(tmp_path):
    from memory_hub.sync.client import SyncClient
    calls = 0

    async def fail(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={'epoch': 'e', 'protocol_version': 1, 'uploads_paused': False})
        if calls == 2:
            return httpx.Response(409, json={'error': 'conflict'})
        raise httpx.ConnectError('offline; sensitive exception must not leak', request=request)

    hub = HubStore(tmp_path / 'hub.db')
    client = SyncClient(hub, 'https://example.test', 'cloud-token',
                        http=httpx.AsyncClient(transport=httpx.MockTransport(fail)))
    try:
        result = await client.sync_once()
        assert result.error in ('conflict', 'offline')
        assert 'sensitive' not in json.dumps(client.status())
    finally:
        await client.aclose()
        hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('lost_response', [0, 1, 4, 'commit'])
async def test_interrupted_large_upload_reuses_manifest_after_restart(tmp_path, lost_response):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        app = httpx.ASGITransport(app=create_app(cloud))
        resumed = []

        async def interrupt(request):
            response = await app.handle_async_request(request)
            suffix = '/commit' if lost_response == 'commit' else f'/chunks/{lost_response}'
            if request.url.path.endswith(suffix) and request.method in ('PUT', 'POST'):
                await response.aclose()
                raise httpx.ReadTimeout('lost chunk response', request=request)
            return response

        a, pa, ca = await device(tmp_path, cloud, 'a', httpx.MockTransport(interrupt))
        try:
            write(a, pa, text='synthetic ' * 140000)
            assert (await ca.sync_once()).error == 'timeout'
            assert cloud.db.execute('SELECT count(*) FROM uploads').fetchone()[0] == 1
            await ca.aclose()
            a.close()
            a = HubStore(tmp_path / 'a' / 'hub.db')
            async def track(request):
                if request.method == 'PUT':
                    resumed.append(int(request.url.path.rsplit('/', 1)[1]))
                return await app.handle_async_request(request)

            ca = SyncClient(a, 'http://localhost', ca.token, http=httpx.AsyncClient(transport=httpx.MockTransport(track)),
                            allow_loopback_http=True)
            assert (await ca.sync_once()).error is None
            if lost_response == 'commit':
                assert resumed == []  # Completed commit is acknowledged without uploading again.
            else:
                assert resumed[0] == lost_response  # Confirmed earlier chunks are not uploaded again.
            assert cloud.db.execute('SELECT count(*) FROM uploads').fetchone()[0] == 1
            assert ca.status()['pending'] == 0
        finally:
            await ca.aclose()
            a.close()


@pytest.mark.asyncio
async def test_offline_large_revision_pulls_global_delete_before_upload(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            mid = write(a, pa)
            await ca.sync_once()
            await cb.sync_once()
            write(a, pa, text='offline large update ' * 70000)
            bm = b.db.execute('SELECT id FROM messages').fetchone()[0]
            b.delete_messages(pb, [bm])
            await cb.sync_once()
            assert (await ca.sync_once()).error is None
            assert a.db.execute('SELECT 1 FROM messages WHERE id=?', (mid,)).fetchone() is None
            assert ca.status()['pending'] == 0
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_worker_stop_cancels_manual_sync_before_database_close(tmp_path):
    from memory_hub.sync.client import SyncClient
    from memory_hub.sync.worker import SyncWorker
    started = asyncio.Event()

    async def pending(request):
        started.set()
        await asyncio.Event().wait()

    hub = HubStore(tmp_path / 'hub.db')
    client = SyncClient(hub, 'https://example.test', 'token',
                        http=httpx.AsyncClient(transport=httpx.MockTransport(pending)))
    worker = SyncWorker(client)
    manual = asyncio.create_task(worker.sync_now())
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(worker.stop(), 1)
    try:
        assert manual.done()
    finally:
        manual.cancel()
        await asyncio.gather(manual, return_exceptions=True)
        await client.aclose()
        hub.close()


@pytest.mark.asyncio
async def test_restored_database_foreign_pending_halts_without_relabeling(tmp_path):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        try:
            write(a, pa)
            backup = tmp_path / 'restored' / 'hub.db'
            backup.parent.mkdir()
            a.backup(backup)
            restored = HubStore(backup)
            other = SyncClient(restored, 'http://localhost', ca.token,
                               http=httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cloud))),
                               allow_loopback_http=True)
            try:
                assert other.local.identity.device_id != ca.local.identity.device_id
                result = await other.sync_once()
                assert result.error == 'identity_reconciliation_required'
                assert cloud.db.execute('SELECT count(*) FROM operations').fetchone()[0] == 0
                assert other.status()['state'] == 'halted'
                with pytest.raises(ValueError):
                    await other.resume_after_reconciliation(deletions_reconciled=True)
                assert all(o.device_id == ca.local.identity.device_id for o in other.local.pending(100))
            finally:
                await other.aclose()
                restored.close()
        finally:
            await ca.aclose()
            a.close()


@pytest.mark.asyncio
async def test_lost_manifest_creation_ack_does_not_reserve_duplicate_upload(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        app = httpx.ASGITransport(app=create_app(cloud))
        lost = False

        async def interrupt(request):
            nonlocal lost
            response = await app.handle_async_request(request)
            if request.url.path == '/v1/uploads' and not lost:
                lost = True
                raise httpx.ReadTimeout('creation ack lost', request=request)
            return response

        a, pa, ca = await device(tmp_path, cloud, 'a', httpx.MockTransport(interrupt))
        try:
            write(a, pa, text='synthetic ' * 140000)
            assert (await ca.sync_once()).error == 'timeout'
            assert (await ca.sync_once()).error is None
            assert cloud.db.execute('SELECT count(*) FROM uploads').fetchone()[0] == 1
        finally:
            await ca.aclose()
            a.close()


@pytest.mark.asyncio
async def test_interrupted_download_restarts_after_acknowledged_chunks(tmp_path):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        app = httpx.ASGITransport(app=create_app(cloud))
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            write(a, pa, text='synthetic large output ' * 65000)
            await ca.sync_once()
            await cb.aclose()

            async def interrupted(request):
                if '/chunks/1' in request.url.path and request.method == 'GET':
                    raise httpx.ReadTimeout('download interrupted', request=request)
                return await app.handle_async_request(request)

            cb = SyncClient(b, 'http://localhost', cb.token,
                            http=httpx.AsyncClient(transport=httpx.MockTransport(interrupted)), allow_loopback_http=True)
            assert (await cb.sync_once()).error == 'timeout'
            assert SyncStore(b).cursor() is None
            await cb.aclose()
            b.close()
            b = HubStore(tmp_path / 'b' / 'hub.db')
            resumed = []

            async def track(request):
                if '/chunks/' in request.url.path:
                    resumed.append(int(request.url.path.rsplit('/', 1)[1]))
                return await app.handle_async_request(request)

            cb = SyncClient(b, 'http://localhost', cb.token,
                            http=httpx.AsyncClient(transport=httpx.MockTransport(track)), allow_loopback_http=True)
            assert (await cb.sync_once()).error is None
            assert resumed[0] == 1
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_partial_chunk_body_timeout_keeps_only_complete_chunks_across_restart(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        app = httpx.ASGITransport(app=create_app(cloud))
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, _, cb = await device(tmp_path, cloud, 'b')
        original = 'artificial partial body 中文 ' * 60000
        try:
            write(a, pa, text=original)
            assert (await ca.sync_once()).error is None
            await cb.aclose()

            class PartialBody(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b'partial synthetic bytes'
                    raise httpx.ReadTimeout('response headers arrived but body stalled')

            async def partial(request):
                response = await app.handle_async_request(request)
                if request.method == 'GET' and request.url.path.endswith('/chunks/1'):
                    expected_length = response.headers['content-length']
                    await response.aclose()
                    return httpx.Response(200, headers={'content-length': expected_length}, stream=PartialBody())
                return response

            cb = SyncClient(b, 'http://localhost', cb.token,
                            http=httpx.AsyncClient(transport=httpx.MockTransport(partial)), allow_loopback_http=True)
            interrupted = await cb.sync_once()
            assert interrupted.error == 'timeout'
            assert [row[0] for row in b.db.execute('SELECT idx FROM sync_download_chunks ORDER BY idx')] == [0]
            assert SyncStore(b).cursor() is None
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
            token = cb.token
            await cb.aclose()
            b.close()
            b = HubStore(tmp_path / 'b' / 'hub.db')
            requested = []

            async def healthy(request):
                if request.method == 'GET' and '/chunks/' in request.url.path:
                    requested.append(int(request.url.path.rsplit('/', 1)[1]))
                return await app.handle_async_request(request)

            cb = SyncClient(b, 'http://localhost', token,
                            http=httpx.AsyncClient(transport=httpx.MockTransport(healthy)), allow_loopback_http=True)
            assert (await cb.sync_once()).error is None
            assert requested[0] == 1
            assert b.db.execute('SELECT text FROM messages').fetchone()[0] == original
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
            assert b.db.execute('SELECT count(*) FROM sync_download_chunks').fetchone()[0] == 0
            assert (await cb.sync_once()).downloaded == 0
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_corrupt_successful_download_discards_cache_and_healthy_retry_succeeds(tmp_path):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        app = httpx.ASGITransport(app=create_app(cloud))
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        healthy_reads = []
        corrupted = False

        async def corrupt_once(request):
            nonlocal corrupted
            response = await app.handle_async_request(request)
            if '/chunks/' in request.url.path:
                raw = await response.aread()
                if not corrupted:
                    corrupted = True
                    return httpx.Response(200, content=b'!' + raw[1:])
                healthy_reads.append(request.url.path)
                return httpx.Response(200, content=raw)
            return response

        try:
            write(a, pa, text='synthetic output ' * 20000)
            await ca.sync_once()
            await cb.aclose()
            cb = SyncClient(b, 'http://localhost', cb.token,
                            http=httpx.AsyncClient(transport=httpx.MockTransport(corrupt_once)), allow_loopback_http=True)
            assert (await cb.sync_once()).error == 'integrity'
            assert SyncStore(b).cursor() is None
            healthy_reads.clear()
            assert (await cb.sync_once()).error is None
            assert healthy_reads
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 1
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_download_count_reports_committed_pages_before_later_timeout(tmp_path):
    from memory_hub.sync.client import SyncClient
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        app = httpx.ASGITransport(app=create_app(cloud))
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            for i in range(150):
                write(a, pa, str(i))
            while (await ca.sync_once()).pending:
                pass
            await cb.aclose()

            async def later_timeout(request):
                if request.url.path == '/v1/sync/pull' and 'cursor' in request.url.params:
                    raise httpx.ReadTimeout('later page lost', request=request)
                return await app.handle_async_request(request)

            cb = SyncClient(b, 'http://localhost', cb.token,
                            http=httpx.AsyncClient(transport=httpx.MockTransport(later_timeout)), allow_loopback_http=True)
            result = await cb.sync_once()
            assert result.error == 'timeout'
            assert result.downloaded == 100
            assert b.db.execute('SELECT count(*) FROM messages').fetchone()[0] == 99
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


def texts(hub):
    return sorted(r[0] for r in hub.db.execute('SELECT text FROM messages'))


def reconnect(hub, cloud, token):
    return SyncClient(hub, 'http://localhost', token,
                      http=httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cloud))),
                      allow_loopback_http=True)


@pytest.mark.asyncio
async def test_inactive_projects_are_parked_without_blocking_other_projects(tmp_path):
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        try:
            only_a = a.create_project('only-a', [])
            gid = await ca.resolve_project('synthetic-root', 'only-a')
            ca.enable_project(only_a, gid)
            write(a, only_a, 'private', 'unshared on b')
            write(a, pa, 'shared', 'shared from a')
            write(b, pb, 'reply', 'shared from b')
            assert (await ca.sync_once()).error is None
            result = await cb.sync_once()
            assert result.error is None and result.pending == 0
            assert texts(b) == ['shared from a', 'shared from b']
            assert cb.status()['remote_unbound'] == [{'global_id': gid, 'messages': 1}]
            assert (await ca.sync_once()).error is None
            assert 'shared from b' in texts(a)

            receiver = b.create_project('only-a', [])
            cb.enable_project(receiver, await cb.resolve_project('synthetic-root', 'only-a'))
            assert 'unshared on b' in texts(b)
            assert cb.status()['remote_unbound'] == []

            cb.pause_project(pb)
            write(a, pa, 'paused', 'sent while paused')
            write(a, pa, 'doomed', 'deleted while parked')
            write(a, only_a, 'more', 'still flowing')
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).error is None
            doomed = a.db.execute("SELECT id FROM messages WHERE text='deleted while parked'").fetchone()[0]
            a.delete_messages(pa, [doomed])
            assert (await ca.sync_once()).error is None
            assert (await cb.sync_once()).error is None
            assert 'still flowing' in texts(b) and 'sent while paused' not in texts(b)
            assert not b.db.execute(
                "SELECT 1 FROM sync_parked WHERE body LIKE '%deleted while parked%'").fetchone()
            cb.enable_project(pb, cb.local.identity.global_project(pb))
            assert 'sent while paused' in texts(b)
            assert 'deleted while parked' not in texts(b)
            assert b.db.execute('SELECT count(*) FROM sync_parked').fetchone()[0] == 0
        finally:
            await ca.aclose()
            await cb.aclose()
            a.close()
            b.close()


@pytest.mark.asyncio
async def test_restore_resume_republishes_local_records_and_deletions(tmp_path):
    path, snapshot = tmp_path / 'cloud.db', tmp_path / 'snapshot.db'
    cloud = ServerStore(path)
    hubs, clients = [], []
    try:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        b, pb, cb = await device(tmp_path, cloud, 'b')
        hubs, clients = [a, b], [ca, cb]
        write(a, pa, 'before', 'before backup')
        write(a, pa, 'gone', 'deleted after backup')
        assert (await ca.sync_once()).error is None
        cloud.backup(snapshot)
        write(a, pa, 'after', 'after backup')
        gone = a.db.execute("SELECT id FROM messages WHERE text='deleted after backup'").fetchone()[0]
        a.delete_messages(pa, [gone])
        write(b, pb, 'reply', 'b after backup')
        for client in (ca, cb, ca):
            assert (await client.sync_once()).error is None
        for client in clients:
            await client.aclose()
        clients = []
        cloud.__exit__()
        ServerStore.restore(path, snapshot)
        cloud = ServerStore(path)
        cloud.resume()
        ca, cb = reconnect(a, cloud, ca.token), reconnect(b, cloud, cb.token)
        clients = [ca, cb]
        for client in clients:
            assert (await client.sync_once()).error == 'epoch_changed'
            await client.resume_after_reconciliation(deletions_reconciled=True)
        for client in (ca, cb, ca):
            assert (await client.sync_once()).error is None
        expected = ['after backup', 'b after backup', 'before backup']
        assert texts(a) == texts(b) == expected
        c, _, cc = await device(tmp_path, cloud, 'c')
        hubs.append(c)
        clients.append(cc)
        assert (await cc.sync_once()).error is None
        assert texts(c) == expected
        bodies = [r[0] for r in cloud.db.execute('SELECT body FROM operations WHERE body IS NOT NULL')]
        assert not any(b'deleted after backup' in body for body in bodies)
        assert sum(b'before backup' in body for body in bodies) == 1
    finally:
        for client in clients:
            await client.aclose()
        for hub in hubs:
            hub.close()
        cloud.__exit__()


@pytest.mark.asyncio
async def test_sync_reports_remaining_backlog_for_prompt_follow_up(tmp_path, monkeypatch):
    from memory_hub.sync import client as module
    from memory_hub.sync.client import SyncResult
    from memory_hub.sync.worker import SyncWorker
    monkeypatch.setattr(module, 'BACKFILL_BATCHES', 1)
    with ServerStore(tmp_path / 'cloud.db') as cloud:
        a, pa, ca = await device(tmp_path, cloud, 'a')
        try:
            old = a.create_project('old', [])
            for i in range(150):
                write(a, old, f'old-{i}')
            ca.enable_project(old, await ca.resolve_project('synthetic-root', 'old'))
            first = await ca.sync_once()
            assert first.error is None and first.more
            while (await ca.sync_once()).more:
                pass
            assert ca.status()['backfill_remaining'] == 0
        finally:
            await ca.aclose()
            a.close()
    worker = SyncWorker(None)
    assert worker.delay(SyncResult(more=True)) == 1
    assert worker.delay(SyncResult()) == 20
    assert worker.delay(SyncResult(error='offline', more=True)) >= 16


@pytest.mark.asyncio
async def test_push_preparation_encodes_linear_number_of_operations(tmp_path, monkeypatch):
    from memory_hub.sync.client import SyncResult
    from memory_hub.sync.protocol import SyncOperation

    with ServerStore(tmp_path / 'cloud.db') as cloud:
        hub, project, client = await device(tmp_path, cloud, 'linear')
        try:
            for i in range(50):
                write(hub, project, str(i), '中文 "\\\n' * 200)
            calls = 0
            original = SyncOperation.encode

            def counted(operation):
                nonlocal calls
                calls += 1
                return original(operation)

            monkeypatch.setattr(SyncOperation, 'encode', counted)
            result = SyncResult()
            await client._push_round(cloud.epoch, result)
            assert result.uploaded == 100
            assert client._pending_count() == 0
            assert cloud.db.execute('SELECT count(*) FROM operations').fetchone()[0] == 100
            # Budget allows sizing, sending and server validation once per op.
            assert calls <= 400
        finally:
            await client.aclose()
            hub.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('margin', [-1, 0, 1])
async def test_push_utf8_and_escaped_text_at_exact_body_limit(tmp_path, monkeypatch, margin):
    from memory_hub.sync import client as client_module
    from memory_hub.sync.client import SyncResult

    with ServerStore(tmp_path / 'cloud.db') as cloud:
        sizes = []
        app = httpx.ASGITransport(app=create_app(cloud))

        async def record(request):
            if request.url.path == '/v1/sync/push':
                sizes.append(len(request.content))
            return await app.handle_async_request(request)

        hub, project, client = await device(tmp_path, cloud, 'boundary', httpx.MockTransport(record))
        try:
            write(hub, project, text='中文 "\\\n' * 100)
            operations = client.local.pending(100)
            exact = len(json.dumps({'operations': [json.loads(o.encode()) for o in operations]},
                                   ensure_ascii=False).encode())
            monkeypatch.setattr(client_module, 'MAX_BODY', exact + margin)
            result = SyncResult()
            await client._push_round(cloud.epoch, result)
            assert result.uploaded == 2
            assert len(sizes) == (2 if margin < 0 else 1)
            assert all(size <= exact + margin for size in sizes)
        finally:
            await client.aclose()
            hub.close()
