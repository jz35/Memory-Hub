"""Synthetic before/after FTS maintenance and upgrade benchmark; no live data."""
import argparse
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import time


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', choices=['before', 'after'], required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--messages', type=int, choices=[10000, 50000], required=True)
    parser.add_argument('--samples', type=int, default=30)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output already exists')
    if args.samples < 1:
        parser.error('samples must be positive')
    return args


def fingerprint(db):
    digest = hashlib.sha256()
    for row in db.execute('SELECT rowid,message_id,chunk,body FROM message_fts ORDER BY rowid'):
        digest.update(json.dumps(tuple(row), ensure_ascii=False).encode())
    return digest.hexdigest()


def allocation(db):
    return (db.execute('PRAGMA page_count').fetchone()[0]
            - db.execute('PRAGMA freelist_count').fetchone()[0])*db.execute('PRAGMA page_size').fetchone()[0]


async def measure(args):
    # Imports happen after selecting the implementation, in a fresh process for each phase.
    sys.path.insert(0, str(args.source_root.resolve()/'src'))
    from benchmark_storage_sync import sample
    from memory_hub.storage.store import HubStore
    from memory_hub.retrieval.text import tokens
    from memory_hub.sync.identity import SyncIdentity

    source_hashes = {}
    for name in ('store.py', 'migrations.py', 'search.py', 'sync/store.py'):
        relative = 'src/memory_hub/'+name
        actual = (args.source_root/relative).read_bytes()
        committed = subprocess.check_output(['git', 'show', args.revision+':'+relative])
        assert actual.replace(b'\r\n', b'\n') == committed.replace(b'\r\n', b'\n'), relative
        source_hashes[relative] = hashlib.sha256(actual).hexdigest()
    directory = args.directory.resolve()
    path = directory/'hub.db'
    if args.phase == 'before':
        directory.mkdir(parents=True, exist_ok=False)
    else:
        assert path.is_file()
    previous_version = None
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as old:
            previous_version = old.execute('PRAGMA user_version').fetchone()[0]
    started = time.perf_counter()
    hub = HubStore(path)
    open_ms = (time.perf_counter()-started)*1000
    with closing(hub):
        preparation = time.perf_counter()
        if args.phase == 'before':
            project = hub.create_project('synthetic', [])
            topics = [hub.create_topic(project, f'人工话题-{i}', []) for i in range(200)]
            ids = []
            with hub.transaction():
                for i in range(args.messages):
                    body = f'同步 benchmark cache 中文检索 record{i} '*(100 if i % 100 == 0 else 2)
                    ids.append(hub.add_message(project, f'chat-{i//100}', 'codex', str(i),
                               'user' if i % 2 == 0 else 'assistant', body,
                               timestamp='2026-10-01T00:00:00Z', source='synthetic', position=i,
                               evidence={'call_id': 'synthetic-call'} if i % 100 == 0 else None))
            for i, topic in enumerate(topics):
                hub.link_messages(project, topic, ids[i::200])
        else:
            project = hub.db.execute("SELECT id FROM projects WHERE name='synthetic'").fetchone()[0]
        preparation_seconds = time.perf_counter()-preparation
        row = hub.db.execute('SELECT * FROM messages WHERE project_id=? ORDER BY seq LIMIT 1', (project,)).fetchone()
        target, text = row['id'], row['text']
        original = fingerprint(hub.db)
        search = {query: hub.search_context(project, query, limit=3, max_chars=1024)
                  for query in ('benchmark', '中文检索', 'record0')}
        search_digest = hashlib.sha256(json.dumps(search, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        schema = hub.db.execute('PRAGMA user_version').fetchone()[0]
        initial_bytes = allocation(hub.db)
        fts_count = hub.db.execute('SELECT count(*) FROM message_fts').fetchone()[0]
        if args.phase == 'after':
            assert schema == 8
            assert hub.db.execute('SELECT count(*) FROM message_chunks').fetchone()[0] == fts_count
            assert not hub.db.execute('SELECT 1 FROM message_fts f LEFT JOIN message_chunks c '
                                      'ON f.rowid=c.fts_rowid WHERE c.fts_rowid IS NULL '
                                      'OR c.message_id!=f.message_id OR c.chunk!=f.chunk').fetchone()
        locate = ('SELECT fts_rowid FROM message_chunks WHERE message_id=?' if args.phase == 'after' else
                  'SELECT rowid FROM message_fts WHERE message_id=?')
        delete_sql = ('DELETE FROM message_fts WHERE rowid IN (SELECT fts_rowid FROM message_chunks WHERE message_id=?)'
                      if args.phase == 'after' else 'DELETE FROM message_fts WHERE message_id=?')
        plans = {name: [r[3] for r in hub.db.execute('EXPLAIN QUERY PLAN '+sql, (target,))]
                 for name, sql in [('locate', locate), ('delete', delete_sql)]}
        steps = 0

        def progress():
            nonlocal steps
            steps += 1
            return 0

        hub.db.set_progress_handler(progress, 1)
        try:
            target_rows = len(hub.db.execute(locate, (target,)).fetchall())
        finally:
            hub.db.set_progress_handler(None, 0)

        def before():
            hub.db.execute('SAVEPOINT benchmark')

        def after(_):
            hub.db.execute('ROLLBACK TO benchmark')
            hub.db.execute('RELEASE benchmark')

        def delete_fts():
            if args.phase == 'after':
                hub._delete_fts(target)
            else:
                hub.db.execute(delete_sql, (target,))

        def reindex():
            delete_fts()
            if args.phase == 'after':
                hub._index_message(target, text)
            else:
                for chunk, start in enumerate(range(0, max(1, len(text)), 1024)):
                    body = ' '.join(tokens(text[max(0, start-64):start+1024]))
                    hub.db.execute('INSERT INTO message_fts VALUES(?,?,?)', (target, chunk, body))

        latency = {}
        latency['locate_target_rowids'] = await sample(hub.db, lambda:hub.db.execute(locate, (target,)).fetchall(), args.samples)
        with hub.transaction():
            for name, operation in (
                ('delete_fts_only', delete_fts), ('reindex_fts_only', reindex),
                ('message_revision', lambda:hub.add_message(project, 'chat-0', 'codex', '0', 'user', text+' revision',
                    timestamp='2026-10-01T00:00:00Z', source='synthetic', position=0, evidence={'call_id': 'synthetic-call'})),
                ('delete_messages_full', lambda:hub.delete_messages(project, [target])),
            ):
                latency[name] = await sample(hub.db, operation, args.samples, before=before, after=after)
        # Keep binding and first device registration outside samples. Each sample is rolled back.
        SyncIdentity(hub).bind_project(project, 'synthetic-project')
        hub._ensure_local_device()

        def write50():
            for i in range(50):
                hub.add_message(project, f'new-session-{i}', 'codex', str(i), 'user',
                                '中文同步 benchmark '*100, source='synthetic', position=i)

        with hub.transaction():
            latency['sync_write_50_transaction_body'] = await sample(hub.db, write50, args.samples, before=before, after=after)
        assert fingerprint(hub.db) == original
        assert hub.db.execute('SELECT count(*) FROM messages').fetchone()[0] == args.messages
        assert not hub.db.execute('SELECT 1 FROM sync_outbox').fetchone()
        # Leave the fixture unbound so the next phase measures identical full deletion semantics.
        hub.db.execute('DELETE FROM sync_projects WHERE local_id=?', (project,))
        result = dict(phase=args.phase, synthetic=True, code_revision=args.revision, source_sha256=source_hashes,
                      messages=args.messages, topics=200, target_chunks=target_rows, fts_rows=fts_count,
                      schema_version=schema, previous_schema_version=previous_version,
                      hub_open_ms=open_ms, preparation_seconds=preparation_seconds,
                      allocated_bytes=initial_bytes, locate_vm_steps=steps, plans=plans, latency=latency,
                      fts_fingerprint=original, search_fingerprint=search_digest)
    result['database_bytes_after_close'] = path.stat().st_size
    wal = Path(str(path)+'-wal')
    result['wal_bytes_after_close'] = wal.stat().st_size if wal.exists() else 0
    if args.phase == 'before':
        v7 = directory/'v7'/'hub.db'
        v7.parent.mkdir()
        with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(v7)) as dest:
            source.backup(dest)
            dest.execute('CREATE TABLE device_names(device_id TEXT PRIMARY KEY,name TEXT NOT NULL,pending INTEGER NOT NULL DEFAULT 0)')
            dest.execute("INSERT INTO device_names VALUES('synthetic-device','Synthetic PC',1)")
            dest.execute('PRAGMA user_version=7')
            dest.commit()
    else:
        result['backups'] = [{'name':p.name, 'bytes':p.stat().st_size} for p in directory.glob('pre-v07-*.sqlite3')]
        v7 = directory/'v7'/'hub.db'
        started = time.perf_counter()
        with closing(HubStore(v7)) as upgraded:
            v7_ms = (time.perf_counter()-started)*1000
            v7_allocated = allocation(upgraded.db)
            assert fingerprint(upgraded.db) == original
            assert tuple(upgraded.db.execute('SELECT * FROM device_names').fetchone()) == (
                'synthetic-device', 'Synthetic PC', 1)
            assert upgraded.db.execute('SELECT count(*) FROM message_chunks').fetchone()[0] == fts_count
        v7_wal = Path(str(v7)+'-wal')
        result['v7_upgrade'] = dict(hub_open_ms=v7_ms, database_bytes=v7.stat().st_size,
                                   allocated_bytes=v7_allocated,
                                   wal_bytes_after_close=v7_wal.stat().st_size if v7_wal.exists() else 0,
                                   backups=[{'name':p.name, 'bytes':p.stat().st_size} for p in v7.parent.glob('pre-v08-*.sqlite3')])
        assert len(result['backups']) == len(result['v7_upgrade']['backups']) == 1
    return result


def main():
    args = arguments()
    result = asyncio.run(measure(args))
    result['environment'] = dict(os=platform.platform(), python=platform.python_version(), sqlite=sqlite3.sqlite_version)
    result['script_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result['methodology'] = ('Same persistent synthetic fixture before/after v6-to-v8 upgrade; 30 traced samples by default. '
                             'Cold OS cache not controlled; maintenance and sync writes are transaction bodies with savepoint rollback, '
                             'exclude BEGIN/COMMIT and network. FTS-only excludes other tables. Full delete includes topics/metadata/exclusions. '
                             'Sync write uses 50 new sessions/messages; original target is long (4 chunks). VM steps measure only rowid lookup. '
                             'Hub open includes lock/backup/migration/index checks; preparation and fingerprints excluded from latency samples. '
                             'v7 copy preserves a pending device name; no live user directory or server contacted.')
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(result, output, indent=2, ensure_ascii=False)
        output.write('\n')
    print(json.dumps({k:result[k] for k in ('phase', 'messages', 'schema_version', 'locate_vm_steps', 'latency')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
