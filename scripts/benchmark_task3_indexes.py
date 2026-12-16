"""Controlled synthetic server-index comparison; never opens a user database."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import tempfile
import time

from benchmark_storage_sync import sample
from memory_hub.sync.protocol import SyncOperation
from memory_hub.sync_server.store import CHUNK_SIZE, ServerStore


INDEXES = {
    'operations_entity': 'operations(entity)',
    'operations_account_seq': 'operations(account,seq)',
    'uploads_entity': 'uploads(entity)',
    'uploads_device': 'uploads(device)',
}


def allocation(db):
    pages = db.execute('PRAGMA page_count').fetchone()[0]
    free = db.execute('PRAGMA freelist_count').fetchone()[0]
    size = db.execute('PRAGMA page_size').fetchone()[0]
    return dict(page_count=pages, freelist_count=free, allocated_bytes=(pages-free)*size)


async def measure(path, operations=100000, uploads=10000, samples=30):
    with ServerStore(path) as cloud:
        # Drop only this benchmark's candidate indexes on its new synthetic DB.
        for name in INDEXES:
            cloud.db.execute('DROP INDEX IF EXISTS '+name)
        token = cloud.enroll(cloud.create_pairing('synthetic'), 'fixture-device')['token']
        device = cloud.authenticate(token)
        project = cloud.resolve(device, 'root', 'synthetic')
        body = SyncOperation(1, 'fixture', 'fixture-device', project, 'entity-0',
                             'message.delete', 1, {}).encode().encode()
        with cloud.transaction():
            cloud.db.executemany('INSERT INTO operations(id,account,project,entity,digest,body) '
                                 'VALUES(?,?,?,?,?,?)', (
                (f'log-{i}', 'synthetic' if i % 10 == 0 else 'other', project,
                 f'entity-{i % 1000}', 'synthetic', body) for i in range(operations)))
            cloud.db.executemany('INSERT INTO uploads VALUES(?,?,?,?,?,?,?,NULL)', (
                (f'upload-{i}', f'device-{i % 100}', project, f'entity-{i % 1000}',
                 128, 'synthetic', time.time()+3600) for i in range(uploads)))
        queries = {
            'entity_cleanup': ('UPDATE operations SET body=NULL WHERE entity=? AND body IS NOT NULL',
                               ('entity-0',)),
            'account_pull': ('SELECT seq,id,digest,length(body),CASE WHEN length(body)<=? THEN body END '
                             'FROM operations WHERE account=? AND seq>? AND body IS NOT NULL ORDER BY seq LIMIT ?',
                             (CHUNK_SIZE, 'synthetic', 0, 101)),
            'upload_entity': ('SELECT id FROM uploads WHERE entity=?', ('entity-0',)),
            'upload_device': ('SELECT sum(size) FROM uploads WHERE device=? AND op_id IS NULL', ('device-0',)),
        }
        deletion = SyncOperation(1, 'delete', 'fixture-device', project, 'entity-0', 'message.delete', 2, {})
        rows = [(f'write-{i}', 'synthetic', project, f'write-entity-{i}', 'synthetic', body) for i in range(1000)]

        def before():
            cloud.db.execute('SAVEPOINT benchmark')

        def after(_):
            cloud.db.execute('ROLLBACK TO benchmark')
            cloud.db.execute('RELEASE benchmark')

        async def snapshot():
            result = dict(allocation=allocation(cloud.db), plans={
                name: [r[3] for r in cloud.db.execute('EXPLAIN QUERY PLAN '+sql, args)]
                for name, (sql, args) in queries.items()})
            result['delete_apply'] = await sample(cloud.db, lambda: cloud.apply(deletion), samples,
                                                   before=before, after=after)
            result['pull'] = await sample(cloud.db, lambda: cloud.pull(device), samples)
            for name in ('upload_entity', 'upload_device'):
                sql, args = queries[name]
                result[name] = await sample(cloud.db, lambda sql=sql, args=args:
                                            cloud.db.execute(sql, args).fetchall(), samples)
            result['insert_1000'] = await sample(cloud.db, lambda: cloud.db.executemany(
                'INSERT INTO operations(id,account,project,entity,digest,body) VALUES(?,?,?,?,?,?)', rows),
                samples, before=before, after=after)
            assert cloud.db.execute('SELECT count(*) FROM operations WHERE body IS NOT NULL').fetchone()[0] == operations
            assert cloud.db.execute('SELECT count(*) FROM uploads').fetchone()[0] == uploads
            return result

        old = await snapshot()
        builds = []
        for name, columns in INDEXES.items():
            previous = allocation(cloud.db)['allocated_bytes']
            start = time.perf_counter()
            cloud.db.execute('CREATE INDEX '+name+' ON '+columns)
            builds.append(dict(name=name, milliseconds=(time.perf_counter()-start)*1000,
                               additional_allocated_bytes=allocation(cloud.db)['allocated_bytes']-previous))
        new = await snapshot()
        assert all(any('SEARCH' in s and 'USING INDEX' in s for s in plan) for plan in new['plans'].values())
        return dict(before=old, after=new, index_builds=builds, operations=operations, uploads=uploads,
                    samples=samples, synthetic=True,
                    methodology='Same temporary DB before/after; valid JSON synthetic log and populated upload table. '
                                'Original benchmark sample() with SQL trace; preparation/rollback excluded. '
                                'insert_1000 is direct SQL inside savepoints, excludes commit/protocol; '
                                'delete is ServerStore.apply including upload cleanup, excludes push/commit; '
                                'pull is direct server method, not a network test.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output already exists')
    with tempfile.TemporaryDirectory(prefix='task3-indexes-') as directory:
        result = asyncio.run(measure(Path(directory)/'cloud.db'))
    root = Path(__file__).resolve().parents[1]
    result['code_revision'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
    result['environment'] = dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                                 os=platform.platform())
    result['script_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write('\n')
    print(json.dumps(result['index_builds'], ensure_ascii=False))


if __name__ == '__main__':
    main()
