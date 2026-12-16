"""Exercise the production sync service over loopback with isolated device stores."""
from contextlib import AsyncExitStack, closing, contextmanager
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time

import psutil
import pytest

from memory_hub.storage.store import HubStore
from memory_hub.sync.client import SyncClient


def cli(database, *args):
    return [sys.executable, '-m', 'memory_hub.sync_server', '--database', str(database), *args]


def admin(database, *args):
    return subprocess.run(cli(database, *args), capture_output=True, text=True,
                          timeout=20, check=True).stdout


@contextmanager
def serving(database, port):
    process = subprocess.Popen(cli(database, 'serve', '--port', str(port)))
    try:
        deadline = time.monotonic() + 15
        while process.poll() is None:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    pytest.fail('sync service did not start')
                time.sleep(0.05)
        assert process.poll() is None, 'sync service exited during startup'
        yield
    finally:
        if sys.platform == 'win32' and process.poll() is None:
            # The venv launcher owns a Python child. Kill only this test's tree;
            # taskkill /T can fail when Windows WMI has exhausted its quota.
            try:
                children = psutil.Process(process.pid).children(recursive=True)
                for child in children:
                    try:
                        child.kill()
                    except psutil.NoSuchProcess:
                        pass
            except psutil.NoSuchProcess:
                pass
            process.kill()
        else:
            process.kill()
        process.wait(timeout=10)


async def device(stack, directory, url, code):
    hub = stack.enter_context(closing(HubStore(directory / 'hub.db')))
    client = SyncClient(hub, url, 'pending-enrollment', allow_loopback_http=True)
    stack.push_async_callback(client.aclose)
    await client.enroll(code)
    project = hub.create_project(directory.name, [])
    client.enable_project(project, await client.resolve_project('shared-root', 'project'))
    return client, project


async def sync(*clients):
    for client in clients:
        result = await client.sync_once()
        assert result.error is None, result
        assert result.pending == 0


def write(client, project, key, text):
    return client.hub.add_message(project, 'session', 'codex', key, 'tool', text,
                                  source='synthetic', position=1)


def texts(client):
    return sorted(row[0] for row in client.hub.db.execute('SELECT text FROM messages'))


@pytest.mark.asyncio
async def test_two_devices_sync_project_and_conversation_archives(tmp_path, unused_tcp_port, monkeypatch):
    from memory_hub.retrieval.web_queries import conversations

    database = tmp_path / 'server.db'
    codes = [json.loads(admin(database, 'pair', '--account', 'archives'))['pairing_code'] for _ in range(2)]
    url = f'http://127.0.0.1:{unused_tcp_port}'
    async with AsyncExitStack() as stack:
        with serving(database, unused_tcp_port):
            a, pa = await device(stack, tmp_path / 'a', url, codes[0])
            b, pb = await device(stack, tmp_path / 'b', url, codes[1])
            write(a, pa, 'm1', 'original')
            a.hub.archives.set(pa, True)
            a.hub.archives.set(pa, True, session_id='codex:session')
            server_status = a._server_status

            async def before_server_upgrade():
                status = await server_status()
                status.pop('archive_states', None)
                return status

            with monkeypatch.context() as old_server:
                old_server.setattr(a, '_server_status', before_server_upgrade)
                result = await a.sync_once()
                assert result.error is None and result.pending == 2
                await sync(b)
                assert texts(b) == ['original']
                assert b.hub.archives.get(pb) is None
            await sync(a, b)
            assert b.hub.archives.get(pb)['archived'] == 1
            assert conversations(b.hub, {'project_id': pb})['items'] == []
            archived = conversations(b.hub, {'project_id': pb, 'archive_filter': 'archived'})['items']
            remote_session = archived[0]['id']

            write(a, pa, 'm2', 'append to archived conversation')
            b.hub.archives.set(pb, False)
            await sync(a, b, a)
            assert a.hub.archives.get(pa)['archived'] == 0
            assert a.hub.archives.get(pa, 'codex:session')['archived'] == 1
            assert texts(a) == texts(b) == ['append to archived conversation', 'original']

            # Both devices change the existing archive while disconnected. The
            # older revision cannot undo the newer one when it arrives later.
            a.hub.archives.set(pa, False, session_id='codex:session')
            b.hub.archives.set(pb, False, session_id=remote_session)
            b.hub.archives.set(pb, True, session_id=remote_session)
            await sync(b, a, b)
            assert a.hub.archives.get(pa, 'codex:session')['archived'] == 1
            assert b.hub.archives.get(pb, remote_session)['archived'] == 1
            b.hub.archives.set(pb, False, session_id=remote_session)
            await sync(b, a)
            assert conversations(a.hub, {'project_id': pa})['items'][0]['archived'] is False


@pytest.mark.asyncio
async def test_two_devices_reconnect_revise_and_delete(tmp_path, unused_tcp_port):
    database = tmp_path / 'server.db'
    codes = [json.loads(admin(database, 'pair', '--account', 'test'))['pairing_code']
             for _ in range(2)]
    url = f'http://127.0.0.1:{unused_tcp_port}'
    async with AsyncExitStack() as stack:
        with serving(database, unused_tcp_port):
            a, pa = await device(stack, tmp_path / 'a', url, codes[0])
            b, pb = await device(stack, tmp_path / 'b', url, codes[1])
            write(a, pa, 'one', 'original')
            write(b, pb, 'two', 'reply')
            await sync(a, b, a)
            assert texts(a) == texts(b) == ['original', 'reply']
            write(a, pa, 'one', 'edited')
            await sync(a, b)
            assert texts(b) == ['edited', 'reply']

        remote_id = b.hub.db.execute("SELECT id FROM messages WHERE text='edited'").fetchone()[0]
        b.hub.delete_messages(pb, [remote_id])
        write(a, pa, 'one', 'stale offline revision')
        write(a, pa, 'three', 'queued')
        for client in (b, a):
            failed = await client.sync_once()
            assert failed.error == 'offline'
            assert failed.pending > 0

        with serving(database, unused_tcp_port):
            await sync(b, a, b)
            assert texts(a) == texts(b) == ['queued', 'reply']
            assert write(a, pa, 'one', 'resurrection attempt') is None


@pytest.mark.asyncio
async def test_normal_server_and_client_restart_preserve_epoch_identity_and_pending_messages(tmp_path, unused_tcp_port):
    database = tmp_path / 'server.db'
    codes = [json.loads(admin(database, 'pair', '--account', 'restart-only'))['pairing_code'] for _ in range(2)]
    url = f'http://127.0.0.1:{unused_tcp_port}'
    async with AsyncExitStack() as stack:
        with serving(database, unused_tcp_port):
            a, pa = await device(stack, tmp_path / 'a', url, codes[0])
            b, pb = await device(stack, tmp_path / 'b', url, codes[1])
            await sync(a, b)
            identity = [client.local.identity.device_id for client in (a, b)]
            epoch = a._state()['epoch']
            tokens = [a.token, b.token]
        for name, client, project in (('a', a, pa), ('b', b, pb)):
            for i in range(10):
                write(client, project, f'{name}-{i}', f'artificial restart {name} {i:02}')
            failed = await client.sync_once()
            assert failed.error == 'offline' and failed.pending == 20
            await client.aclose()
            client.hub.close()
        with serving(database, unused_tcp_port):
            reopened = []
            try:
                for name, token in zip(('a', 'b'), tokens, strict=True):
                    hub = HubStore(tmp_path / name / 'hub.db')
                    client = SyncClient(hub, url, token, allow_loopback_http=True)
                    reopened.append(client)
                await sync(reopened[0], reopened[1], reopened[0])
                expected = [f'artificial restart {name} {i:02}' for name in ('a', 'b') for i in range(10)]
                for index, client in enumerate(reopened):
                    assert client.local.identity.device_id == identity[index]
                    assert client._state()['epoch'] == epoch
                    assert texts(client) == expected
                await sync(*reopened)
                assert all(len(texts(client)) == 20 for client in reopened)
            finally:
                for client in reopened:
                    await client.aclose()
                    client.hub.close()


def test_backup_while_service_holds_lock(tmp_path, unused_tcp_port):
    database = tmp_path / 'server.db'
    admin(database, 'pair', '--account', 'snapshot-test')
    with serving(database, unused_tcp_port):
        snapshot = Path(admin(database, 'backup-rotate', str(tmp_path / 'copies'), '--keep', '1').strip())
        with closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro', uri=True)) as copy:
            assert copy.execute('PRAGMA integrity_check').fetchone() == ('ok',)
            assert copy.execute('SELECT epoch FROM meta').fetchone()[0]
