"""Benchmark regressions must catch invalid samples rather than assert machine speed."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib.util
from pathlib import Path
from threading import Event, Lock, current_thread

import pytest

from memory_hub.storage.store import HubStore


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/benchmark_storage_sync.py'


def benchmark():
    spec = importlib.util.spec_from_file_location('benchmark_storage_sync', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_percentiles_use_nearest_rank_and_track_sample_count():
    result = benchmark().summarize(list(range(1, 31)))
    assert result['samples'] == 30
    assert result['p50_ms'] == 15.5
    assert result['p95_ms'] == 29


def test_small_benchmark_exercises_endpoints_and_rolls_back_maintenance(tmp_path):
    result = asyncio.run(benchmark().measure(tmp_path, 300, samples=3, server_operations=200,
                                            queue_sizes=(100,)))
    assert result['dataset']['messages'] == 300
    assert result['dataset']['topics'] == 200
    assert result['schema_version'] >= 6
    for metric in ('search_cold_first_page', 'search_warm_second_page', 'search_warm_third_page',
                   'read_conversation', 'get_topic_context', 'web_conversations_30',
                   'message_revision', 'message_delete', 'push_100_operations',
                   'pull_100_operations', 'server_delete', 'tombstone_100'):
        sample = result['latency'][metric]
        assert sample['samples'] == 3, metric
        assert sample['p95_ms'] >= sample['p50_ms'] >= 0
    assert result['checks']['maintenance_rollback_preserved_messages'] is True
    assert result['checks']['web_page_items'] == 30
    assert result['checks']['push_acknowledged_per_sample'] == 100
    assert result['checks']['warm_pages_have_no_duplicates'] is True
    assert result['server']['operation_count'] == 200
    assert 'operations' in str(result['server']['query_plans']['delete'])
    assert result['environment']['sqlite']


def test_measurement_excludes_setup_and_verification_queries():
    import sqlite3

    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE records(value INTEGER)')
        result = asyncio.run(benchmark().sample(
            db, lambda: db.execute('SELECT value FROM records').fetchall(), 3,
            before=lambda: db.execute('INSERT INTO records VALUES(1)'),
            after=lambda _: db.execute('SELECT count(*) FROM records').fetchone()))
        assert result['sql_statements_per_sample'] == {'min': 1, 'max': 1}
        assert db.execute('SELECT count(*) FROM records').fetchone()[0] == 3


def test_continuous_load_measures_real_collection_and_retains_safe_cache_policy(tmp_path):
    result = benchmark().continuous_metrics(tmp_path, 300, seconds=.7, query_interval=.02, write_rate=5)
    assert result['cache_policy'] == 'total_changes + data_version; unchanged'
    loads = {row['load']: row for row in result['loads']}
    assert set(loads) == {'read_only', 'metadata_only', 'append_5_per_second'}
    for row in loads.values():
        assert row['requests'] > 0
        assert row['cache']['hits'] + row['cache']['misses'] == row['cache']['requests']
        assert row['latency']['samples'] == row['requests']
        assert row['memory']['peak_rss_bytes'] >= row['memory']['start_rss_bytes'] > 0
        assert row['queries_preserved_frozen_page'] is True
        assert row['backlog_after_drain'] == 0
    assert loads['read_only']['cache']['misses'] == 0
    assert loads['metadata_only']['metadata_commits'] > 0
    assert loads['metadata_only']['cache']['invalidations'] > 0
    append = loads['append_5_per_second']
    assert append['produced'] > 0
    assert append['collected_after_drain'] == append['produced']
    assert append['append_ids_and_bodies_verified'] is True


@pytest.mark.parametrize('seconds,interval,rate', [(0, .05, 5), (1, 0, 5), (1, .05, 0)])
def test_continuous_load_rejects_invalid_schedule_before_creating_data(tmp_path, seconds, interval, rate):
    with pytest.raises(ValueError):
        benchmark().continuous_metrics(tmp_path, 300, seconds=seconds, query_interval=interval, write_rate=rate)
    assert list(tmp_path.iterdir()) == []


def test_backlog_sampling_waits_for_collector_before_observing_producer(tmp_path):
    with closing(HubStore(tmp_path / 'hub.db')) as hub, ThreadPoolExecutor(1) as workers:
        project = hub.create_project('artificial', [])
        database_lock = hub.lock
        waiting = Event()
        main = current_thread()

        class ObservedLock:
            def __enter__(self):
                if current_thread() is not main:
                    waiting.set()
                database_lock.acquire()

            def __exit__(self, *args):
                database_lock.release()

        hub.lock = ObservedLock()
        produced = []
        with database_lock:
            sample = workers.submit(benchmark().collection_backlog, hub, produced, 0, Lock())
            assert waiting.wait(3)
            produced.extend(range(20))
            with hub.transaction():
                for i in range(10):
                    hub.add_message(project, 'fixture', 'codex', str(i), 'user', 'artificial backlog',
                                    source='synthetic', position=i)
        assert sample.result(timeout=3) == 10
