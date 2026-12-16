"""Synthetic, isolated storage/sync baseline. Never opens a user data directory."""
import argparse
import asyncio
from contextlib import closing
import inspect
import hashlib
import json
import math
from pathlib import Path
import platform
import sqlite3
import statistics
import subprocess
import tempfile
from threading import Event, Lock, Thread
import time

import psutil

import httpx
from starlette.applications import Starlette

from memory_hub.config import HubConfig
from memory_hub.ingestion.collector import Collector
from memory_hub.models import Source
from memory_hub.api.app import LocalAuth
from memory_hub.storage.store import HubStore
from memory_hub.sync.client import SyncClient, SyncResult
from memory_hub.sync.protocol import SyncOperation
from memory_hub.sync.store import SyncStore
from memory_hub.sync_server.app import create_app
from memory_hub.sync_server.store import ServerStore, CHUNK_SIZE
from memory_hub.api.web import BrowserSessions, routes
from memory_hub.runtime import Runtime, RuntimeSlot


def summarize(values):
    ordered = sorted(values)
    if not ordered:
        raise ValueError('at least one sample required')
    return dict(samples=len(values), p50_ms=statistics.median(values),
                p95_ms=ordered[math.ceil(len(values) * .95) - 1], min_ms=ordered[0], max_ms=ordered[-1])


class ObservedStore(HubStore):
    """Benchmark-only counters; production cache validity rules remain untouched."""
    def __init__(self, path):
        super().__init__(path)
        self.cache_counts = dict(requests=0, hits=0, misses=0, invalidations=0, ranking_builds=0)

    def _uncached_ranked_hits(self, *args):
        self.cache_counts['ranking_builds'] += 1
        return super()._uncached_ranked_hits(*args)

    def _ranked_hits(self, *args):
        with self.lock:
            previous = self._search_cache
            before = self.cache_counts['ranking_builds']
            result = super()._ranked_hits(*args)
            miss = self.cache_counts['ranking_builds'] != before
            self.cache_counts['requests'] += 1
            self.cache_counts['misses' if miss else 'hits'] += 1
            self.cache_counts['invalidations'] += int(miss and previous is not None)
            return result


def collection_backlog(hub, produced, baseline, producer_lock):
    # Align both observations; never capture production before waiting on a
    # collector commit. The producer lock also covers file publication/counting.
    with hub.lock, producer_lock:
        produced_count = len(produced)
        collected_count = hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] - baseline
    return produced_count - collected_count


def continuous_metrics(root, messages, seconds=60, query_interval=.05, write_rate=5):
    if (messages < 30 or not 0 < seconds <= 3600 or not 0 < query_interval <= seconds
            or not 0 < write_rate <= 1000):
        raise ValueError('invalid continuous workload size or schedule')
    result = dict(cache_policy='total_changes + data_version; unchanged', loads=[],
                  methodology=dict(duration_seconds=seconds, query_interval_seconds=query_interval,
                                   writes_per_second=write_rate, collector_interval_seconds=.05,
                                   query='same second-page cursor; insertion snapshot frozen before append',
                                   timing='public search_context including lock wait; no SQL tracing',
                                   backlog='produced minus collected, sampled after queries; plus end/drain counts',
                                   memory='process RSS; includes interpreter and fixture; sampled after queries'))
    for load in ('read_only', 'metadata_only', 'append_5_per_second'):
        result['loads'].append(continuous_load(Path(root) / load, messages, seconds, query_interval, write_rate, load))
    return result


def continuous_load(root, messages, seconds, query_interval, write_rate, load):
    root.mkdir(parents=True, exist_ok=False)
    with closing(ObservedStore(root / 'hub.db')) as hub:
        project = hub.create_project('artificial-task6', [])
        with hub.transaction():
            for i in range(messages):
                hub.add_message(project, f'base-{i // 100}', 'codex', str(i), 'user',
                                f'continuousbenchmark 中文人工记录 record{i}', source='synthetic', position=i)
        source_path = root / 'artificial.jsonl'
        source_path.touch()
        collector = Collector(hub, [Source('codex', str(source_path), project)])
        collector.scan_once()
        first = hub.search_context(project, 'continuousbenchmark', limit=10)
        cursor = first['next_cursor']
        expected_ids = [row['id'] for row in hub.search_context(
            project, 'continuousbenchmark', limit=10, cursor=cursor)['items']]
        hub.cache_counts = dict.fromkeys(hub.cache_counts, 0)
        stop, ready = Event(), Event()
        producer_lock = Lock()
        errors, produced_keys, times = [], [], []
        metadata_commits = 0
        process = psutil.Process()
        start_rss = peak_rss = process.memory_info().rss
        peak_backlog = 0

        def collected():
            with hub.lock:
                return hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] - messages

        def writer():
            nonlocal metadata_commits
            ready.wait()
            try:
                for i in range(math.ceil(seconds * write_rate)):
                    due = start + i / write_rate
                    if stop.wait(max(0, due - time.perf_counter())) or time.perf_counter() >= deadline:
                        return
                    if load == 'metadata_only':
                        with hub.transaction():
                            hub.save_checkpoint('artificial-metadata', {'offset': i})
                            hub.diagnostic('artificial-metadata', 'ok')
                        metadata_commits += 1
                    else:
                        key = f'append-{i}'
                        event = dict(type='response_item', payload=dict(type='message', id=key, role='user',
                                     content=[dict(type='input_text', text=f'continuousbenchmark artificial {key}')]))
                        with producer_lock:
                            with source_path.open('ab') as stream:
                                stream.write((json.dumps(event) + '\n').encode())
                            produced_keys.append(key)
            except BaseException as exc:
                errors.append(exc)
                stop.set()

        def scan():
            ready.wait()
            try:
                while not stop.is_set():
                    collector.scan_once()
                    if stop.wait(.05):
                        break
            except BaseException as exc:
                errors.append(exc)
                stop.set()

        threads = []
        if load != 'read_only':
            threads.append(Thread(target=writer, daemon=True))
        if load == 'append_5_per_second':
            threads.append(Thread(target=scan, daemon=True))
        for thread in threads:
            thread.start()
        start = time.perf_counter()
        deadline = start + seconds
        ready.set()
        try:
            while time.perf_counter() < deadline and not stop.is_set():
                before = time.perf_counter()
                with hub.lock:
                    page = hub.search_context(project, 'continuousbenchmark', limit=10, cursor=cursor)
                times.append((time.perf_counter() - before) * 1000)
                assert [row['id'] for row in page['items']] == expected_ids
                peak_rss = max(peak_rss, process.memory_info().rss)
                peak_backlog = max(peak_backlog, collection_backlog(hub, produced_keys, messages, producer_lock))
                stop.wait(min(max(0, query_interval - (time.perf_counter() - before)),
                              max(0, deadline - time.perf_counter())))
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=10)
            if any(thread.is_alive() for thread in threads):
                raise RuntimeError('continuous workload worker did not stop')
        elapsed = time.perf_counter() - start
        if errors:
            raise RuntimeError('continuous writer failed') from errors[0]
        collected_end = collected()
        counts = dict(hub.cache_counts)
        drain_start = time.perf_counter()
        collector.scan_once()
        collected_final = collected()
        with hub.lock:
            actual = {row['native_key']: row['text'] for row in hub.db.execute(
                "SELECT native_key,text FROM messages WHERE session_id NOT LIKE 'codex:base-%'")}
        assert actual == {key: f'continuousbenchmark artificial {key}' for key in produced_keys}
        assert source_path.stat().st_size == hub.checkpoint(collector.key(collector.sources[0], source_path))['offset']
        return dict(load=load, duration_seconds=elapsed, requests=len(times), latency=summarize(times),
                    cache={**counts, 'hit_rate': counts['hits'] / counts['requests'] if counts['requests'] else 0},
                    memory=dict(start_rss_bytes=start_rss, peak_rss_bytes=peak_rss),
                    produced=len(produced_keys), producer_target=math.ceil(seconds * write_rate) if load != 'read_only' else 0,
                    metadata_commits=metadata_commits, collected_at_end=collected_end,
                    collected_after_drain=collected_final, backlog_at_end=len(produced_keys) - collected_end,
                    peak_sampled_backlog=peak_backlog, backlog_after_drain=len(produced_keys) - collected_final,
                    drain_seconds=time.perf_counter() - drain_start, queries_preserved_frozen_page=True,
                    append_ids_and_bodies_verified=True)


async def sample(db, operation, count, *, before=None, after=None):
    times, queries = [], []
    for _ in range(count):
        if before:
            before()
        statements = 0

        def trace(sql):
            nonlocal statements
            # SQLite may trace virtual-table internals prefixed with '--'.
            if not sql.lstrip().startswith('--'):
                statements += 1

        db.set_trace_callback(trace)
        try:
            start = time.perf_counter()
            result = operation()
            if inspect.isawaitable(result):
                result = await result
            elapsed = (time.perf_counter() - start) * 1000
        finally:
            db.set_trace_callback(None)
        times.append(elapsed)
        queries.append(statements)
        if after:
            after(result)
    return {**summarize(times), 'sql_statements_per_sample': dict(min=min(queries), max=max(queries))}


def rollback_sample(hub):
    hub.db.execute('ROLLBACK TO benchmark')
    hub.db.execute('RELEASE benchmark')


async def local_metrics(root, messages, samples, queue_sizes, metrics):
    preparation_start = time.perf_counter()
    with closing(HubStore(root / 'search' / 'hub.db')) as hub:
        project = hub.create_project('synthetic', [])
        topics = [hub.create_topic(project, f'人工话题-{i}', []) for i in range(200)]
        width = max(1, min(100, messages // 30))
        ids, text = [], []
        start = time.perf_counter()
        with hub.transaction():
            for i in range(messages):
                body = (f'同步 benchmark cache 中文检索 record{i} ' * (100 if i % 100 == 0 else 2))
                text.append(body)
                ids.append(hub.add_message(project, f'chat-{i // width}', 'codex', str(i),
                                           'user' if i % 2 == 0 else 'assistant', body,
                                           timestamp='2026-10-01T00:00:00Z', source='synthetic', position=i))
        ingest = time.perf_counter() - start
        for index, topic in enumerate(topics):
            hub.link_messages(project, topic, ids[index::200])
        metrics['preparation_seconds']['local_corpus_and_topics'] = time.perf_counter() - preparation_start
        metrics['ingest'] = dict(seconds=ingest, messages_per_second=messages / ingest,
                                 includes='add_message in one outer transaction; topic linking excluded')
        metrics['schema_version'] = hub.db.execute('PRAGMA user_version').fetchone()[0]
        metrics['dataset'] = dict(messages=messages, topics=200, sessions=math.ceil(messages / width),
                                  long_message_every=100, text_characters=sum(map(len, text)))
        latency = metrics['latency']
        latency['search_cold_first_page'] = await sample(
            hub.db, lambda: hub.search_context(project, 'benchmark', limit=10), samples,
            before=lambda: setattr(hub, '_search_cache', None))
        first = hub.search_context(project, 'benchmark', limit=10)
        second = hub.search_context(project, 'benchmark', limit=10, cursor=first['next_cursor'])
        third = hub.search_context(project, 'benchmark', limit=10, cursor=second['next_cursor'])
        seen = [item['id'] for page in (first, second, third) for item in page['items']]
        assert len(seen) == len(set(seen)) == 30
        metrics['checks']['warm_pages_have_no_duplicates'] = True
        for name, cursor in [('search_warm_second_page', first['next_cursor']),
                             ('search_warm_third_page', second['next_cursor'])]:
            latency[name] = await sample(hub.db, lambda c=cursor: hub.search_context(
                project, 'benchmark', limit=10, cursor=c), samples)
        latency['read_conversation'] = await sample(hub.db, lambda: hub.read_conversation(
            project, 'codex:chat-0', limit=30), samples)
        latency['get_topic_context'] = await sample(hub.db, lambda: hub.get_topic_context(
            project, topics[0]), samples)
        config = HubConfig(hub.path.parent, read_token='synthetic-read', admin_token='synthetic-admin')
        sessions = BrowserSessions(config)
        slot = RuntimeSlot(Runtime(config=config, store=hub))
        app = LocalAuth(Starlette(routes=routes(slot, config, sessions, None)), config, sessions)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:8765') as http:
            login = await http.post('/api/ui/session', json={'ticket': sessions.ticket()['ticket']},
                                    headers={'Origin': 'http://127.0.0.1:8765'})
            assert login.status_code == 200

            async def conversations():
                response = await http.get('/api/ui/conversations', params={'project_id': project})
                response.raise_for_status()
                result = response.json()
                assert len(result['items']) == 30
                metrics['checks']['web_page_items'] = len(result['items'])
                return result

            latency['web_conversations_30'] = await sample(hub.db, conversations, samples)
        def before():
            hub.db.execute('SAVEPOINT benchmark')

        def after(_):
            rollback_sample(hub)
        with hub.transaction():
            latency['message_revision'] = await sample(hub.db, lambda: hub.add_message(
                project, 'chat-0', 'codex', '0', 'user', text[0] + ' revision',
                timestamp='2026-10-01T00:00:00Z', source='synthetic', position=0), samples, before=before, after=after)
            latency['message_delete'] = await sample(hub.db, lambda: hub.delete_messages(
                project, [ids[0]]), samples, before=before, after=after)
        assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == messages
        assert hub.db.execute('SELECT text FROM messages WHERE id=?', (ids[0],)).fetchone()[0] == text[0]
        metrics['checks']['maintenance_rollback_preserved_messages'] = True
        metrics['storage'] = dict(sqlite_bytes=hub.path.stat().st_size,
                                  wal_bytes=Path(str(hub.path) + '-wal').stat().st_size,
                                  stage='after corpus, topics and rolled-back maintenance; before queue seeding')
        sync = SyncStore(hub)
        for size in queue_sizes:
            with hub.transaction():
                hub.db.execute('DELETE FROM sync_outbox')
                hub.db.executemany('INSERT INTO sync_outbox(op_id,body) VALUES(?,?)', (
                    (str(i), SyncOperation(1, str(i), 'device', 'project', str(i),
                                          'message.delete', 1, {}).encode()) for i in range(size)))

            def check_delete(_, size=size):
                assert hub.db.execute('SELECT count(*) FROM sync_outbox').fetchone()[0] == size - 1
                assert not hub.db.execute("SELECT 1 FROM sync_outbox WHERE json_extract(body,'$.entity_id')=?",
                                          (str(size // 2),)).fetchone()
                rollback_sample(hub)

            latency[f'tombstone_{size}'] = await sample(hub.db, lambda size=size: sync._tombstone(
                str(size // 2), 'project'), samples, before=before, after=check_delete)


async def transfer_metrics(root, samples, metrics):
    with ServerStore(root / 'transfer.db') as cloud, closing(HubStore(root / 'sender' / 'hub.db')) as hub:
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(cloud)))
        client = SyncClient(hub, 'http://localhost', 'enrolling', http=http, allow_loopback_http=True)
        try:
            await client.enroll(cloud.create_pairing('synthetic'))
            project = hub.create_project('synthetic', [])
            client.enable_project(project, await client.resolve_project('synthetic', 'root'))
            round_number = 0
            batch_preparation = []

            def seed_batch():
                nonlocal round_number
                start = time.perf_counter()
                with hub.transaction():
                    for i in range(50):
                        hub.add_message(project, f'chat-{round_number}-{i}', 'codex', str(i), 'user',
                                        '中文同步 "\\\n benchmark ' * 100, source='synthetic', position=i)
                batch_preparation.append((time.perf_counter() - start) * 1000)
                round_number += 1

            async def push():
                result = SyncResult()
                await client._push_round(cloud.epoch, result)
                assert result.uploaded == 100 and client._pending_count() == 0
                metrics['checks']['push_acknowledged_per_sample'] = result.uploaded

            metrics['latency']['push_100_operations'] = await sample(cloud.db, push, samples, before=seed_batch)
            device = cloud.authenticate(client.token)

            def pull():
                page = cloud.pull(device)
                assert len(page['operations']) == 100
                return page

            metrics['latency']['pull_100_operations'] = await sample(cloud.db, pull, samples)
            metrics['preparation_seconds']['sync_batches'] = sum(batch_preparation) / 1000
            metrics['latency']['sync_enabled_ingest_50_messages'] = summarize(batch_preparation)
            metrics['transfer'] = dict(operations_uploaded=samples * 100,
                                       stored_body_bytes=cloud.db.execute('SELECT sum(length(body)) FROM operations').fetchone()[0],
                                       push_transport='in-process ASGI, real push API plus client work; no public network',
                                       pull_transport='direct server pull method; excludes HTTP, client and final response encoding',
                                       push_samples='consecutive fresh batches; receipt log grows by 100 per sample',
                                       sql_scope='server connection only; push time includes client work; pull time is server method only')
        finally:
            await client.aclose()


async def server_metrics(root, operations, samples, metrics):
    with ServerStore(root / 'log.db') as cloud:
        token = cloud.enroll(cloud.create_pairing('synthetic'), 'fixture-device')['token']
        device = cloud.authenticate(token)
        project = cloud.resolve(device, 'root', 'synthetic')
        start = time.perf_counter()
        with cloud.transaction():
            for i in range(operations):
                entity = f'entity-{i % 1000}'
                body = SyncOperation(1, f'log-{i}', 'fixture-device', project, entity,
                                     'message.delete', 1, {}).encode().encode()
                cloud.db.execute('INSERT INTO operations(id,account,project,entity,digest,body) VALUES(?,?,?,?,?,?)',
                                 (f'log-{i}', 'synthetic' if i % 10 == 0 else 'other', project, entity, 'synthetic', body))
        prep = time.perf_counter() - start
        metrics['preparation_seconds']['server_operation_log'] = prep
        queries = dict(
            delete=('UPDATE operations SET body=NULL WHERE entity=? AND body IS NOT NULL', ('entity-0',)),
            pull=('SELECT seq,id,digest,length(body),CASE WHEN length(body)<=? THEN body END FROM operations '
                  'WHERE account=? AND seq>? AND body IS NOT NULL ORDER BY seq LIMIT ?',
                  (CHUNK_SIZE, 'synthetic', 0, 101)),
            upload_entity=('SELECT id FROM uploads WHERE entity=?', ('entity-0',)),
            upload_device=('SELECT sum(size) FROM uploads WHERE device=? AND op_id IS NULL', ('fixture-device',)))
        plans = {name: [r[3] for r in cloud.db.execute('EXPLAIN QUERY PLAN ' + sql, args)]
                 for name, (sql, args) in queries.items()}
        deletion = SyncOperation(1, 'delete-sample', 'fixture-device', project, 'entity-0', 'message.delete', 2, {})
        def before():
            cloud.db.execute('SAVEPOINT benchmark')

        def after(_):
            rollback_sample(cloud)
        metrics['latency']['server_delete'] = await sample(cloud.db, lambda: cloud.apply(deletion),
                                                          samples, before=before, after=after)
        metrics['latency']['server_pull_large_log'] = await sample(cloud.db, lambda: cloud.pull(device), samples)
        assert cloud.db.execute('SELECT count(*) FROM operations WHERE body IS NOT NULL').fetchone()[0] == operations
        metrics['server'] = dict(operation_count=operations, preparation_seconds=prep, target_account_fraction=.1,
                                 query_plans=plans, note='SQL workload only; synthetic log seeded directly, not a protocol acceptance test')


async def measure(root, messages, samples=30, server_operations=100000, queue_sizes=(100, 10000, 50000)):
    if messages < 300 or samples < 1 or server_operations < 100:
        raise ValueError('requires messages>=300, samples>=1 and server_operations>=100')
    start = time.perf_counter()
    metrics = dict(synthetic=True, environment=dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                                                   os=platform.platform(), machine=platform.machine()),
                   methodology=dict(percentile='nearest-rank p95; median p50',
                                    cold='rank cache cleared each sample; OS disk cache not flushed',
                                    timing='preparation and rollback excluded; SQL tracing enabled during samples',
                                    maintenance='message_revision/message_delete: public method inside outer transaction; BEGIN/COMMIT excluded',
                                    server_delete='apply-only inside savepoint; excludes push authorization, receipt append and commit',
                                    tombstone='private queue cleanup only; excludes full message deletion and commit'),
                   latency={}, checks={}, preparation_seconds={})
    await local_metrics(root, messages, samples, queue_sizes, metrics)
    await transfer_metrics(root, samples, metrics)
    await server_metrics(root, server_operations, samples, metrics)
    metrics['total_seconds'] = time.perf_counter() - start
    metrics['messages'] = messages
    return metrics


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--messages', type=int, default=50000)
    parser.add_argument('--samples', type=int, default=30)
    parser.add_argument('--server-operations', type=int, default=100000)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--continuous', action='store_true', help='only run three isolated continuous collection loads')
    parser.add_argument('--duration', type=float, default=60, help='seconds per continuous load')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output already exists; choose a new report path')
    with tempfile.TemporaryDirectory(prefix='memory-hub-benchmark-') as directory:
        if args.continuous:
            result = dict(synthetic=True, messages=args.messages,
                          environment=dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                                           os=platform.platform(), machine=platform.machine()),
                          continuous=continuous_metrics(Path(directory), args.messages, seconds=args.duration))
        else:
            result = await measure(Path(directory), args.messages, args.samples, args.server_operations)
    result['code_revision'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True,
                                                      cwd=Path(__file__).resolve().parents[1]).strip()
    result['benchmark_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write('\n')
    keys = ('continuous',) if args.continuous else ('dataset', 'total_seconds', 'checks')
    print(json.dumps({k: result[k] for k in keys}, ensure_ascii=False))


if __name__ == '__main__':
    asyncio.run(main())
