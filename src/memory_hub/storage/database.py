"""The one connection, lock and transaction for a local hub database."""

from contextlib import contextmanager, suppress
from pathlib import Path
import sqlite3

from ..retrieval.text import event_time
from ..sync.identity import get_device_id
from ..sync.store import SyncStore
from .lock_timing import make_lock
from .migrations import migrate
from .project_stats import register

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS paths(path TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id));
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,tool TEXT NOT NULL,source_session_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL,
 project_id TEXT NOT NULL REFERENCES projects(id),session_id TEXT NOT NULL REFERENCES sessions(id),
 native_key TEXT NOT NULL,role TEXT NOT NULL,text TEXT NOT NULL,timestamp TEXT NOT NULL,
 collected_at TEXT NOT NULL,source TEXT NOT NULL,position INTEGER NOT NULL,evidence TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1,UNIQUE(session_id,native_key));
CREATE INDEX IF NOT EXISTS messages_project ON messages(project_id,seq);
CREATE TABLE IF NOT EXISTS revisions(message_id TEXT,revision INTEGER,text TEXT,evidence TEXT,changed_at TEXT,
 PRIMARY KEY(message_id,revision));
CREATE TABLE IF NOT EXISTS topics(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),
 name TEXT NOT NULL,aliases TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'provisional',merged_into TEXT);
CREATE TABLE IF NOT EXISTS links(topic_id TEXT REFERENCES topics(id),message_id TEXT REFERENCES messages(id)
 ON DELETE CASCADE,method TEXT NOT NULL,PRIMARY KEY(topic_id,message_id));
CREATE TABLE IF NOT EXISTS exclusions(session_id TEXT NOT NULL,native_key TEXT NOT NULL,
 PRIMARY KEY(session_id,native_key));
CREATE TABLE IF NOT EXISTS link_exclusions(topic_id TEXT,message_id TEXT,PRIMARY KEY(topic_id,message_id));
CREATE TABLE IF NOT EXISTS unassigned(source_id TEXT,native_key TEXT,payload TEXT,PRIMARY KEY(source_id,native_key));
CREATE TABLE IF NOT EXISTS checkpoints(source_id TEXT PRIMARY KEY,state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS diagnostics(source_id TEXT PRIMARY KEY,status TEXT,detail TEXT,updated_at TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(message_id UNINDEXED,chunk UNINDEXED,body);
CREATE TABLE IF NOT EXISTS discovery_roots(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),
 tool TEXT NOT NULL,root TEXT NOT NULL,identity TEXT NOT NULL,enabled INTEGER NOT NULL,created REAL NOT NULL,
 UNIQUE(project_id,tool,root));
CREATE TABLE IF NOT EXISTS discovery_files(root_id TEXT NOT NULL REFERENCES discovery_roots(id),
 path TEXT NOT NULL,status TEXT NOT NULL,checked INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(root_id,path));
CREATE TABLE IF NOT EXISTS scout_seen(key TEXT PRIMARY KEY,path TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auto_projects(project_id TEXT PRIMARY KEY REFERENCES projects(id),path TEXT NOT NULL,
 created REAL NOT NULL);

"""


DEFAULT_CACHE_SIZE_KIB = -16000
DEFAULT_WAL_AUTOCHECKPOINT = 10000
DEFAULT_BUSY_TIMEOUT_MS = 5000
BULK_CACHE_SIZE_KIB = -65536
BULK_WAL_AUTOCHECKPOINT = 32768
TRUNCATE_BUSY_TIMEOUT_MS = 50


class Database:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = make_lock()
        self.depth = 0
        self.tx_cache = None
        self.after_commit = set()
        self._pending_fts: list[tuple[str, str, tuple | None]] = []
        self._local_device_id = None
        self._local_device_registered = False
        self._sync_store = None
        self.owner = None
        self.db = sqlite3.connect(
            self.path,
            isolation_level=None,
            check_same_thread=False,
            timeout=DEFAULT_BUSY_TIMEOUT_MS / 1000,
        )
        register(self.db)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("event_time", 2, event_time, deterministic=True)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self.db.execute(f"PRAGMA cache_size={DEFAULT_CACHE_SIZE_KIB}")
        self.db.execute("PRAGMA mmap_size=268435456")
        self.db.execute(f"PRAGMA wal_autocheckpoint={DEFAULT_WAL_AUTOCHECKPOINT}")
        try:
            migrate(self.db, self.path, SCHEMA)
            # Additive index also applies to existing v6 stores, without a schema-version change.
            self.db.execute('CREATE INDEX IF NOT EXISTS messages_project_session_seq '
                            'ON messages(project_id,session_id,seq)')
            self.db.execute('CREATE INDEX IF NOT EXISTS links_message_topic '
                            'ON links(message_id,topic_id)')
            self.has_fts_meta = bool(
                self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fts_meta'").fetchone()
            )
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def set_bulk_import_mode(self, enabled: bool) -> None:
        with self.lock:
            if enabled:
                self.db.execute(f"PRAGMA cache_size={BULK_CACHE_SIZE_KIB}")
                self.db.execute(f"PRAGMA wal_autocheckpoint={BULK_WAL_AUTOCHECKPOINT}")
                return
            with suppress(sqlite3.ProgrammingError):
                self.db.execute(f"PRAGMA cache_size={DEFAULT_CACHE_SIZE_KIB}")
                self.db.execute(f"PRAGMA wal_autocheckpoint={DEFAULT_WAL_AUTOCHECKPOINT}")
                if self.depth == 0:
                    with suppress(sqlite3.OperationalError):
                        self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                        self.db.execute(f"PRAGMA busy_timeout={TRUNCATE_BUSY_TIMEOUT_MS}")
                        try:
                            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        finally:
                            self.db.execute(f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}")
                self.db.execute("PRAGMA shrink_memory")

    @property
    def local_device_id(self) -> str:
        with self.lock:
            if self._local_device_id is None:
                self._local_device_id = get_device_id(self.path.parent)
            return self._local_device_id

    def ensure_local_device(self):
        with self.lock:
            if not self._local_device_registered:
                with self.transaction():
                    self.db.execute('INSERT OR IGNORE INTO sync_devices VALUES(?)', (self.local_device_id,))
                    self._local_device_registered = True

    @property
    def sync_store(self) -> SyncStore:
        with self.lock:
            if self._sync_store is None:
                self._sync_store = SyncStore(self.owner)
            return self._sync_store

    def clear_tx_cache(self):
        if self.tx_cache is not None:
            self.tx_cache.clear()

    def enqueue_fts(self, message_id: str, text: str, meta=None) -> None:
        self._pending_fts.append((message_id, text, meta))

    def remove_pending_fts(self, message_id: str) -> None:
        if self._pending_fts:
            self._pending_fts = [item for item in self._pending_fts if item[0] != message_id]

    def truncate_pending_fts(self, mark: int) -> None:
        del self._pending_fts[mark:]

    def flush_pending_fts(self) -> None:
        if self._pending_fts and self.owner is not None:
            items, self._pending_fts = self._pending_fts, []
            self.owner.messages._flush_fts_batch(items)

    @contextmanager
    def transaction(self):
        with self.lock:
            outer = self.depth == 0
            if outer:
                self.db.execute("BEGIN IMMEDIATE")
                self.tx_cache = {}
            self.depth += 1
            try:
                yield
                if outer:
                    self.flush_pending_fts()
                    self.db.execute("COMMIT")
            except BaseException:
                if outer:
                    self._pending_fts.clear()
                    # The cached identity survives a rollback, but its first
                    # device registration may have been rolled back with it.
                    self._local_device_registered = False
                    if self.owner is not None:
                        self.owner.topics._matcher_cache.clear()
                    self.db.execute("ROLLBACK")
                raise
            finally:
                self.depth -= 1
                if outer:
                    self.tx_cache = None
                    callbacks, self.after_commit = self.after_commit, set()
            if outer:
                for callback in callbacks:
                    callback()
