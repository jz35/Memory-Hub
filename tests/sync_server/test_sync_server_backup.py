from contextlib import closing
import sqlite3
import subprocess
import sys

import pytest

from memory_hub.sync_server.backup import online_backup, rotate
from memory_hub.sync_server.store import ServerStore


def test_rotate_online(tmp_path):
    database = tmp_path / 'live.db'
    directory = tmp_path / 'backups'
    directory.mkdir()
    unrelated = directory / 'manual.sqlite3'
    unrelated.touch()
    with ServerStore(database) as live:
        for i in range(3):
            live.db.execute('CREATE TABLE IF NOT EXISTS probe(value INTEGER)')
            live.db.execute('INSERT INTO probe VALUES (?)', (i,))
            live.db.commit()
            subprocess.run([sys.executable, '-m', 'memory_hub.sync_server',
                            '--database', str(database), 'backup-rotate', str(directory),
                            '--keep', '2'], check=True, timeout=20)
        subprocess.run([sys.executable, '-m', 'memory_hub.sync_server',
                        '--database', str(database), 'backup', str(unrelated)], check=True, timeout=20)
        with closing(sqlite3.connect(unrelated)) as db:
            assert db.execute('SELECT count(*) FROM probe').fetchone() == (3,)
        with pytest.raises(ValueError, match='separate path'):
            online_backup(database, database)
    snapshots = sorted(directory.glob('memory-hub-*.sqlite3'))
    assert len(snapshots) == 2
    for path, expected in zip(snapshots, [2, 3], strict=True):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('SELECT count(*) FROM probe').fetchone() == (expected,)
    assert unrelated.exists()


def test_failed_copy_preserves_snapshot(tmp_path):
    database = tmp_path / 'live.db'
    with ServerStore(database):
        pass
    directory = tmp_path / 'copies'
    previous = rotate(database, directory, 1)
    contents = previous.read_bytes()
    database.write_bytes(b'invalid database')
    with pytest.raises(sqlite3.DatabaseError):
        rotate(database, directory, 1)
    with pytest.raises(sqlite3.DatabaseError):
        online_backup(database, previous)
    assert previous.read_bytes() == contents
    assert set(directory.iterdir()) == {previous, *directory.glob('*.lock')}
    with pytest.raises(ValueError):
        rotate(database, directory, 0)
