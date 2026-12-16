"""Publish and prune consistent snapshots without acquiring the service lock."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import os
import re
import sqlite3
import tempfile

from ..config import InstanceLock


def online_backup(database, destination):
    database = Path(database).resolve(strict=True)
    destination = Path(destination).resolve()
    if destination == database or (destination.exists() and destination.samefile(database)):
        raise ValueError('backup must use a separate path')
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        staging = Path(temporary.name)
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(staging)) as target:
                source.backup(target)
        staging.replace(destination)
    finally:
        staging.unlink(missing_ok=True)


def rotate(database, directory, keep):
    if keep < 1:
        raise ValueError('keep must be positive')
    database = Path(database).resolve(strict=True)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    identity = sha256(os.fsencode(os.path.normcase(database))).hexdigest()[:24]
    prefix = f'memory-hub-{identity}-'
    pattern = re.compile(re.escape(prefix) + r'[0-9]{20}\.sqlite3')
    with InstanceLock(directory, prefix + 'rotation.lock'):
        snapshots = sorted(path for path in directory.iterdir()
                           if pattern.fullmatch(path.name) and path.is_file()
                           and not path.is_symlink() and path.resolve() != database)
        sequence = int(snapshots[-1].stem[len(prefix):]) + 1 if snapshots else 1
        destination = directory / f'{prefix}{sequence:020d}.sqlite3'
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        online_backup(database, destination)
        for expired in snapshots[:max(0, len(snapshots) + 1 - keep)]:
            expired.unlink()
        return destination
