"""Collector reads must honor the same connection lock as UI queries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.storage.store import HubStore


def test_checkpoint_read_waits_for_ui_connection_lock(tmp_path):
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        entered = Event()
        checkpoint = store.checkpoint

        def observed(key):
            entered.set()
            return checkpoint(key)

        store.checkpoint = observed
        with ThreadPoolExecutor(1) as workers:
            with store.lock:
                # UI conversation queries own this lock through cursor iteration,
                # including SQLite's Python event_time callback.
                work = workers.submit(store.checkpoint, 'collector-source')
                assert entered.wait(2)
                with pytest.raises(TimeoutError):
                    work.result(timeout=.1)
            assert work.result(timeout=3) == {}


@pytest.mark.parametrize('kind', ['jsonl', 'rewritten', 'snapshot'])
def test_collector_never_accesses_connection_outside_store_lock(tmp_path, kind):
    with closing(HubStore(tmp_path / 'hub.sqlite3')) as store:
        project = store.create_project('fixture', [])
        path = tmp_path / ('source.txt' if kind == 'snapshot' else 'source.jsonl')
        path.write_text('user:\nSynthetic message\n' if kind == 'snapshot' else '', encoding='utf-8')
        collector = Collector(store, [Source('cursor' if kind == 'snapshot' else 'codex', str(path), project)])
        collector.scan_once()
        if kind == 'rewritten':
            key = collector.key(collector.sources[0], path)
            checkpoint = store.checkpoint(key)
            checkpoint['identity'] = 'replaced-file'
            with store.transaction():
                store.save_checkpoint(key, checkpoint)
        path.write_text(path.read_text(encoding='utf-8') + '\n', encoding='utf-8')
        unsafe = []
        connection = store.db

        class CheckedConnection:
            def execute(self, sql, *args):
                if not store.lock._is_owned():
                    unsafe.append(sql)
                return connection.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(connection, name)

        store.db = CheckedConnection()
        collector.scan_once()
        assert not unsafe, f'Collector bypassed the shared connection lock: {unsafe}'
